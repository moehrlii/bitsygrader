from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ..utils.threads import run_in_thread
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

    def _resolve_existing(self, key: str) -> Path:
        path = self._resolve_key(key)
        if not path.is_file():
            raise StorageObjectNotFoundError(f"Storage key not found: {key}")
        return path

    @contextmanager
    def _atomic_write(self, key: str) -> Iterator[BinaryIO]:
        target = self._resolve_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                yield handle
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    @run_in_thread
    def put_bytes(self, key: str, data: bytes) -> int:
        with self._atomic_write(key) as handle:
            return handle.write(data)

    @run_in_thread
    def put_file(self, key: str, source_path: Path) -> int:
        source_path = Path(source_path)
        if not source_path.is_file():
            raise StorageObjectNotFoundError(f"Source file does not exist: {source_path}")
        with source_path.open("rb") as source, self._atomic_write(key) as handle:
            shutil.copyfileobj(source, handle, self.DEFAULT_CHUNK_SIZE)
            return handle.tell()

    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes] | Iterable[bytes],
    ) -> int:
        with self._atomic_write(key) as handle:
            if hasattr(chunks, "__aiter__"):
                async for chunk in chunks:
                    await asyncio.to_thread(handle.write, chunk)
            else:
                for chunk in chunks:
                    await asyncio.to_thread(handle.write, chunk)
            return handle.tell()

    @run_in_thread
    def get_bytes(self, key: str) -> bytes:
        return self._resolve_existing(key).read_bytes()

    async def open_read_stream(
        self,
        key: str,
        chunk_size: int = StorageBackend.DEFAULT_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        target = await asyncio.to_thread(self._resolve_existing, key)
        handle = await asyncio.to_thread(target.open, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    @run_in_thread
    def stage_to_path(self, key: str, dest_path: Path) -> int:
        source = self._resolve_existing(key)
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest_path)
        return dest_path.stat().st_size

    @run_in_thread
    def size(self, key: str) -> int:
        return self._resolve_existing(key).stat().st_size

    @run_in_thread
    def exists(self, key: str) -> bool:
        return self._resolve_key(key).is_file()

    @run_in_thread
    def delete(self, key: str) -> bool:
        target = self._resolve_key(key)
        if not target.is_file():
            return False
        target.unlink()

        # Remove directories that are empty now
        parent = target.parent
        while parent != self.root_dir:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True
