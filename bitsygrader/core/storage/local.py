from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

from .base import (
    StorageBackend,
    StorageError,
    StorageObjectNotFoundError,
    validate_storage_key,
)


class LocalStorageBackend(StorageBackend):
    """Filesystem-backed StorageBackend"""

    def __init__(self, root_dir: str | Path):
        if not root_dir:
            raise StorageError("LocalStorageBackend requires a non-empty root_dir.")
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, key: str) -> Path:
        clean_key = validate_storage_key(key)
        candidate = (self.root_dir / clean_key).resolve()
        if candidate == self.root_dir or self.root_dir not in candidate.parents:
            raise StorageError(f"Storage key '{key}' escapes storage root.")
        return candidate

    def _write_bytes_sync(self, target: Path, data: bytes) -> int:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
            os.replace(tmp_path, target)
            return len(data)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    async def put_bytes(self, key: str, data: bytes) -> int:
        target = self._resolve_key(key)
        return await asyncio.to_thread(self._write_bytes_sync, target, data)

    def _copy_file_sync(self, source_path: Path, target: Path, chunk_size: int) -> int:
        if not source_path.is_file():
            raise StorageObjectNotFoundError(f"Source file does not exist: {source_path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        total = 0
        try:
            with source_path.open("rb") as src, os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = src.read(chunk_size)
                    if not chunk:
                        break
                    dst.write(chunk)
                    total += len(chunk)
                dst.flush()
            os.replace(tmp_path, target)
            return total
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    async def put_file(self, key: str, source_path: Path) -> int:
        target = self._resolve_key(key)
        return await asyncio.to_thread(
            self._copy_file_sync,
            Path(source_path),
            target,
            self.DEFAULT_CHUNK_SIZE,
        )

    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes] | Iterable[bytes],
    ) -> int:
        target = self._resolve_key(key)
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        fd, tmp_name = await asyncio.to_thread(
            tempfile.mkstemp,
            prefix=".tmp-",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        handle = os.fdopen(fd, "wb")
        total = 0
        try:
            if hasattr(chunks, "__aiter__"):
                async for chunk in chunks:  # type: ignore[union-attr]
                    if chunk:
                        await asyncio.to_thread(handle.write, chunk)
                        total += len(chunk)
            else:
                for chunk in chunks:  # type: ignore[union-attr]
                    if chunk:
                        await asyncio.to_thread(handle.write, chunk)
                        total += len(chunk)
            await asyncio.to_thread(handle.flush)
            await asyncio.to_thread(handle.close)
            handle = None  # type: ignore[assignment]
            await asyncio.to_thread(os.replace, tmp_path, target)
            return total
        except Exception:
            if handle is not None:
                await asyncio.to_thread(handle.close)
            await asyncio.to_thread(tmp_path.unlink, True)
            raise

    def _read_bytes_sync(self, target: Path) -> bytes:
        if not target.is_file():
            raise StorageObjectNotFoundError(f"Storage key not found: {target.name}")
        return target.read_bytes()

    async def get_bytes(self, key: str) -> bytes:
        target = self._resolve_key(key)
        return await asyncio.to_thread(self._read_bytes_sync, target)

    async def open_read_stream(
        self,
        key: str,
        chunk_size: int = StorageBackend.DEFAULT_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        target = self._resolve_key(key)
        exists = await asyncio.to_thread(target.is_file)
        if not exists:
            raise StorageObjectNotFoundError(f"Storage key not found: {key}")

        handle = await asyncio.to_thread(target.open, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    def _stage_to_path_sync(self, source: Path, dest_path: Path, chunk_size: int) -> int:
        if not source.is_file():
            raise StorageObjectNotFoundError(f"Storage key not found: {source.name}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        with source.open("rb") as src, dest_path.open("wb") as dst:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                dst.write(chunk)
                total += len(chunk)
        return total

    async def stage_to_path(self, key: str, dest_path: Path) -> int:
        source = self._resolve_key(key)
        return await asyncio.to_thread(
            self._stage_to_path_sync,
            source,
            Path(dest_path),
            self.DEFAULT_CHUNK_SIZE,
        )

    def _size_sync(self, target: Path, key: str) -> int:
        if not target.is_file():
            raise StorageObjectNotFoundError(f"Storage key not found: {key}")
        return target.stat().st_size

    async def size(self, key: str) -> int:
        target = self._resolve_key(key)
        return await asyncio.to_thread(self._size_sync, target, key)

    async def exists(self, key: str) -> bool:
        target = self._resolve_key(key)
        return await asyncio.to_thread(target.is_file)

    def _delete_sync(self, target: Path) -> bool:
        if not target.is_file():
            return False
        target.unlink()
        parent = target.parent
        while parent != self.root_dir and self.root_dir in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True

    async def delete(self, key: str) -> bool:
        target = self._resolve_key(key)
        return await asyncio.to_thread(self._delete_sync, target)
