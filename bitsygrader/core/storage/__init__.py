from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from .archive import (
    ArchiveAssetEntry,
    ArchiveSecurityError,
    extract_assignment_bundle,
    extract_assignment_bundle_sync,
    normalize_archive_relpath,
    sanitize_relative_path,
    stream_assignment_bundle_tar_gz,
)
from .base import (
    StorageBackend,
    StorageError,
    StorageObjectNotFoundError,
    validate_storage_key,
)
from .local import LocalStorageBackend

if TYPE_CHECKING:
    from bitsygrader.config.config import BitsyGraderConfig


def create_storage_backend(config: "BitsyGraderConfig") -> StorageBackend:
    storage_cfg = getattr(config, "storage", None)

    backend_path = (
        getattr(storage_cfg, "backend_class", "")
        if storage_cfg is not None
        else ""
    ) or "bitsygrader.core.storage.local.LocalStorageBackend"

    root_path = (
        getattr(storage_cfg, "root_path", "") if storage_cfg is not None else ""
    ) or "assets"

    if backend_path == "bitsygrader.core.storage.local.LocalStorageBackend":
        return LocalStorageBackend(root_path)

    module_name, class_name = backend_path.rsplit(".", 1)
    module = importlib.import_module(module_name)
    backend_cls = getattr(module, class_name)

    try:
        return backend_cls(config=config)
    except TypeError:
        return backend_cls(root_path)


__all__ = [
    "ArchiveAssetEntry",
    "ArchiveSecurityError",
    "LocalStorageBackend",
    "StorageBackend",
    "StorageError",
    "StorageObjectNotFoundError",
    "create_storage_backend",
    "extract_assignment_bundle",
    "extract_assignment_bundle_sync",
    "normalize_archive_relpath",
    "sanitize_relative_path",
    "stream_assignment_bundle_tar_gz",
    "validate_storage_key",
]
