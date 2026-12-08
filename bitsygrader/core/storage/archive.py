from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import tarfile
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import StorageBackend, StorageObjectNotFoundError

"""Raised when an archive contains unsafe paths or unsupported member types."""
class ArchiveSecurityError(ValueError):
    pass

@dataclass(frozen=True)
class ArchiveAssetEntry:
    relative_path: str
    storage_key: str
    size: int | None = None


def sanitize_relative_path(base_dir: Path, relative_path: str | Path) -> Path:
    resolved_base = base_dir.resolve()
    raw = str(relative_path).replace("\\", "/").strip()
    if not raw or raw.startswith("/"):
        raise ArchiveSecurityError(f"Unsafe relative path: '{relative_path}'")

    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or "\x00" in part:
            raise ArchiveSecurityError(f"Path traversal detected in '{relative_path}'")
        parts.append(part)

    if not parts:
        raise ArchiveSecurityError(f"Empty relative path: '{relative_path}'")

    target = (resolved_base / Path(*parts)).resolve()
    if target == resolved_base or resolved_base not in target.parents:
        raise ArchiveSecurityError(f"Path '{relative_path}' escapes base directory")
    return target


def normalize_archive_relpath(relative_path: str) -> str:
    raw = str(relative_path).replace("\\", "/").strip().lstrip("/")
    if not raw:
        raise ArchiveSecurityError("Archive member path cannot be empty.")
    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or "\x00" in part:
            raise ArchiveSecurityError(f"Unsafe archive member path: '{relative_path}'")
        parts.append(part)
    if not parts:
        raise ArchiveSecurityError(f"Unsafe archive member path: '{relative_path}'")
    return "/".join(parts)


class _ChunkQueueBuffer:

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._buffered = 0

    def write(self, data: bytes | memoryview) -> int:
        raw = bytes(data)
        if raw:
            self._chunks.append(raw)
            self._buffered += len(raw)
        return len(raw)

    def flush(self) -> None:
        pass

    @property
    def buffered_bytes(self) -> int:
        return self._buffered

    def drain(self) -> bytes:
        if not self._chunks:
            return b""
        payload = b"".join(self._chunks)
        self._chunks.clear()
        self._buffered = 0
        return payload


async def stream_assignment_bundle_tar_gz(
    *,
    metadata: dict[str, Any],
    notebooks: Iterable[tuple[str, str]],
    assets: Iterable[ArchiveAssetEntry],
    storage: StorageBackend | None,
    chunk_size: int = 64 * 1024,
) -> AsyncIterator[bytes]:
    """Stream an assignment fetch bundle as a `.tar.gz` archive.

    Archive layout:
      - metadata.json
      - notebooks/<relative_path>
      - assets/<relative_path>
    """
    sink = _ChunkQueueBuffer()
    now = int(time.time())
    tar = tarfile.open(mode="w|gz", fileobj=sink)
    try:
        meta_bytes = json.dumps(metadata).encode("utf-8")
        meta_info = tarfile.TarInfo(name="metadata.json")
        meta_info.size = len(meta_bytes)
        meta_info.mtime = now
        meta_info.mode = 0o644
        tar.addfile(meta_info, io.BytesIO(meta_bytes))
        if sink.buffered_bytes >= chunk_size:
            yield sink.drain()

        for rel_name, nb_json in notebooks:
            clean_rel = normalize_archive_relpath(rel_name)
            nb_bytes = nb_json.encode("utf-8")
            info = tarfile.TarInfo(name=f"notebooks/{clean_rel}")
            info.size = len(nb_bytes)
            info.mtime = now
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(nb_bytes))
            if sink.buffered_bytes >= chunk_size:
                yield sink.drain()

        if storage is not None:
            for asset in assets:
                try:
                    actual_size = await storage.size(asset.storage_key)
                except StorageObjectNotFoundError:
                    continue

                clean_rel = normalize_archive_relpath(asset.relative_path)
                info = tarfile.TarInfo(name=f"assets/{clean_rel}")
                info.size = actual_size
                info.mtime = now
                info.mode = 0o644

                # Write tar header manually so we can stream file chunks async
                header_buf = info.tobuf(tar.format, tar.encoding, tar.errors)
                tar.fileobj.write(header_buf)  # type: ignore[union-attr]
                tar.offset += len(header_buf)

                written = 0
                async for data_chunk in storage.open_read_stream(
                    asset.storage_key,
                    chunk_size=chunk_size,
                ):
                    if not data_chunk:
                        continue
                    remaining = actual_size - written
                    if remaining <= 0:
                        break
                    to_write = data_chunk[:remaining]
                    tar.fileobj.write(to_write)  # type: ignore[union-attr]
                    written += len(to_write)
                    tar.offset += len(to_write)
                    if sink.buffered_bytes >= chunk_size:
                        yield sink.drain()

                if written < actual_size:
                    pad_short = b"\x00" * (actual_size - written)
                    tar.fileobj.write(pad_short)  # type: ignore[union-attr]
                    tar.offset += len(pad_short)

                blocks, remainder = divmod(actual_size, tarfile.BLOCKSIZE)
                if remainder > 0:
                    padding = b"\x00" * (tarfile.BLOCKSIZE - remainder)
                    tar.fileobj.write(padding)  # type: ignore[union-attr]
                    tar.offset += len(padding)
                tar.members.append(info)

                if sink.buffered_bytes >= chunk_size:
                    yield sink.drain()
    finally:
        tar.close()

    tail = sink.drain()
    if tail:
        yield tail


def _extract_assignment_bundle_sync(
    archive_path: Path,
    dest_dir: Path,
    *,
    read_only: bool = False,
    skip_existing: bool = False,
    chunk_size: int = 64 * 1024,
) -> dict[str, Any]:
    dest_dir = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    metadata: dict[str, Any] = {}

    file_mode = (
        stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
        if read_only
        else stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH
    )

    with archive_path.open("rb") as raw_fh, tarfile.open(mode="r|gz", fileobj=raw_fh) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ArchiveSecurityError(
                    f"Unsupported tar member type for '{member.name}' (links and special files are forbidden)."
                )

            norm_name = normalize_archive_relpath(member.name)
            extracted = tar.extractfile(member)
            if extracted is None:
                continue

            with extracted:
                if norm_name == "metadata.json":
                    metadata = json.loads(extracted.read().decode("utf-8"))
                    continue

                if norm_name.startswith("notebooks/"):
                    rel_target = norm_name[len("notebooks/") :]
                elif norm_name.startswith("assets/"):
                    rel_target = norm_name[len("assets/") :]
                else:
                    raise ArchiveSecurityError(f"Unexpected bundle entry '{member.name}'")

                safe_target = sanitize_relative_path(dest_dir, rel_target)
                if skip_existing and safe_target.exists():
                    continue

                safe_target.parent.mkdir(parents=True, exist_ok=True)
                if safe_target.exists():
                    try:
                        safe_target.chmod(stat.S_IRUSR | stat.S_IWUSR)
                    except OSError:
                        pass

                with safe_target.open("wb") as out_fh:
                    while True:
                        buf = extracted.read(chunk_size)
                        if not buf:
                            break
                        out_fh.write(buf)

                try:
                    os.chmod(safe_target, file_mode)
                except OSError:
                    pass

    return metadata


async def extract_assignment_bundle(
    archive_path: Path,
    dest_dir: Path,
    *,
    read_only: bool = False,
    skip_existing: bool = False,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _extract_assignment_bundle_sync,
        archive_path,
        dest_dir,
        read_only=read_only,
        skip_existing=skip_existing,
    )
