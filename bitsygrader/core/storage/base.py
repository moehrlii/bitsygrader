from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable
from pathlib import Path


class StorageError(Exception):
    pass

class StorageObjectNotFoundError(StorageError, FileNotFoundError):
    pass

def validate_storage_key(key: str) -> str:
    if not key or not isinstance(key, str):
        raise StorageError("Storage key must be a non-empty string.")

    normalized = key.strip().replace("\\", "/")
    if normalized.startswith("/") or normalized.endswith("/"):
        raise StorageError(f"Invalid storage key '{key}': leading or trailing slash not allowed.")

    parts = normalized.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise StorageError(f"Invalid storage key '{key}': path traversal segment not allowed.")
        if "\x00" in part:
            raise StorageError("Invalid storage key: null byte not allowed.")

    return "/".join(parts)


class StorageBackend(ABC):

    DEFAULT_CHUNK_SIZE = 64 * 1024

    @abstractmethod
    async def put_bytes(self, key: str, data: bytes) -> int:
        pass

    @abstractmethod
    async def put_file(self, key: str, source_path: Path) -> int:
        pass

    @abstractmethod
    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes] | Iterable[bytes],
    ) -> int:
        pass

    @abstractmethod
    async def get_bytes(self, key: str) -> bytes:
        pass

    @abstractmethod
    def open_read_stream(
        self,
        key: str,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        pass

    @abstractmethod
    async def stage_to_path(self, key: str, dest_path: Path) -> int:
        pass

    @abstractmethod
    async def size(self, key: str) -> int:
        pass

    @abstractmethod
    async def exists(self, key: str) -> bool:
        pass

    @abstractmethod
    async def delete(self, key: str) -> bool:
        pass

    async def delete_many(self, keys: Iterable[str]) -> int:
        removed = 0
        for key in keys:
            if await self.delete(key):
                removed += 1
        return removed
