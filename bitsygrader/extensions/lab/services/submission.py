from __future__ import annotations

import asyncio
import os
from pathlib import Path

from bitsygrader.core.storage import sanitize_relative_path
from bitsygrader.core.utils.hub import HubApiClient
from bitsygrader.extensions.lab.schemas.base import LabAPIResponse


class LabSubmissionService:
    def __init__(self, hub_client: HubApiClient, workspace_root: Path | str | None = None):
        self.hub_client = hub_client
        self.workspace_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else Path(os.getcwd()).resolve()
        )

    def _collect_submission_notebooks_sync(
        self,
        base_dir: Path,
    ) -> list[tuple[str, str, Path, str]]:
        if not base_dir.is_dir():
            raise FileNotFoundError(f"Assignment directory does not exist: {base_dir}")

        solution_root = (base_dir / "solution").resolve()
        collected: list[tuple[str, str, Path, str]] = []

        for root, dirnames, filenames in os.walk(base_dir):
            # Exclude fetched solution directory and hidden/checkpoint directories
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".")
                and d != "__pycache__"
                and (Path(root) / d).resolve() != solution_root
            ]
            for fname in sorted(filenames):
                if not fname.endswith(".ipynb"):
                    continue
                full_path = (Path(root) / fname).resolve()
                rel = full_path.relative_to(base_dir).as_posix()
                collected.append(("notebooks", rel, full_path, "application/x-ipynb+json"))

        return collected

    async def submit_assignment(self, course_id: str, assignment_id: str) -> LabAPIResponse:
        try:
            base_dir = sanitize_relative_path(
                self.workspace_root,
                Path("courses") / course_id / assignment_id,
            )
            file_fields = await asyncio.to_thread(
                self._collect_submission_notebooks_sync,
                base_dir,
            )
            if not file_fields:
                return LabAPIResponse.error_response("No notebook files found in assignment directory.")

            data = await self.hub_client.upload_hub_service_files(
                api_path=f"courses/{course_id}/assignments/{assignment_id}/submit",
                file_fields=file_fields,
            )
            return LabAPIResponse.model_validate(data)
        except Exception as e:
            return LabAPIResponse.error_response(f"Failed to submit assignment: {str(e)}")
