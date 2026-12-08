from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import nbformat

from bitsygrader.autograde.executors.base import extract_cell_results

try:
    from nbclient import NotebookClient
    from nbclient.exceptions import CellExecutionError
except ImportError:
    NotebookClient = None
    CellExecutionError = Exception


def _resolve_bundle_paths(bundle_dir: Path, result_filename: str) -> tuple[Path, Path, Path | None]:
    control_dir = bundle_dir / "control"
    if (control_dir / "submission.ipynb").is_file():
        notebook_path = control_dir / "submission.ipynb"
        result_path = control_dir / result_filename
    else:
        notebook_path = bundle_dir / "submission.ipynb"
        result_path = bundle_dir / result_filename

    work_dir = bundle_dir / "work"
    return notebook_path, result_path, (work_dir if work_dir.is_dir() else None)


def run_notebook(bundle_dir: Path, result_filename: str = "results.json") -> dict[str, Any]:
    """Execute a prepared bundle's notebook in an isolated working directory"""
    if NotebookClient is None:
        raise RuntimeError("nbclient is unavailable in the runner environment")

    notebook_path, result_path, staged_work_dir = _resolve_bundle_paths(bundle_dir, result_filename)
    nb = nbformat.read(notebook_path, as_version=nbformat.NO_CONVERT)
    kernel_name = (
        nb.metadata.get("kernelspec", {}).get("name")
        if isinstance(nb.metadata, dict)
        else None
    )

    status = "ok"
    error_info: dict[str, Any] | None = None

    with tempfile.TemporaryDirectory(prefix="bitsygrader-work-") as isolated_work:
        work_path = Path(isolated_work)
        if staged_work_dir is not None:
            shutil.copytree(staged_work_dir, work_path, dirs_exist_ok=True)

        client = NotebookClient(
            nb,
            timeout=600,
            resources={"metadata": {"path": str(work_path)}},
            allow_errors=True,
            kernel_name=kernel_name,
        )

        try:
            executed = client.execute()
        except CellExecutionError as exc:
            executed = getattr(exc, "working_notebook", nb)
            status = "error"
            error_info = {"message": str(exc)}
        except Exception as exc:
            executed = nb
            status = "error"
            error_info = {"message": str(exc)}

    cell_results = extract_cell_results(executed)
    payload: dict[str, Any] = {
        "cells": cell_results,
        "status": status,
        "error": error_info,
    }
    result_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(result_path, 0o600)
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BitsyGrader isolated notebook runner")
    parser.add_argument("bundle", type=Path, help="Path to the prepared job bundle")
    parser.add_argument("--result", default="results.json", help="Relative filename for result JSON")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    args = parse_args()
    run_notebook(args.bundle, args.result)


if __name__ == "__main__":
    main()
