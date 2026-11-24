from __future__ import annotations

import os
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from sqlalchemy import and_, or_, update
from sqlalchemy.exc import IntegrityError

from ..exceptions import DatabaseError
from ..models.job import DistributedLock
from ..utils import utc_now
from .connection import DatabaseManager


class DistributedLockManager:
    """Database-backed distributed lease lock safe across multiple service replicas."""

    def __init__(self, db_mgr: DatabaseManager, instance_prefix: str | None = None):
        self.db_mgr = db_mgr
        host = socket.gethostname()
        self.instance_prefix = instance_prefix or f"{host}:{os.getpid()}"

    def _new_owner_token(self) -> str:
        return f"{self.instance_prefix}:{uuid.uuid4().hex[:12]}"

    def try_acquire_sync(
        self,
        name: str,
        ttl_seconds: int = 300,
        owner_token: str | None = None,
    ) -> str | None:
        now = utc_now()
        expires_at = now + timedelta(seconds=max(1, ttl_seconds))
        token = owner_token or self._new_owner_token()

        # Fast path: claim existing expired lock or renew lock already held by `token`
        with self.db_mgr.get_session() as session:
            stmt = (
                update(DistributedLock)
                .where(
                    and_(
                        DistributedLock.name == name,
                        or_(
                            DistributedLock.expires_at <= now,
                            DistributedLock.owner_id == token,
                        ),
                    )
                )
                .values(
                    owner_id=token,
                    expires_at=expires_at,
                    acquired_at=now,
                )
            )
            res = session.execute(stmt)
            if res.rowcount and res.rowcount > 0:
                return token

            existing = session.get(DistributedLock, name)
            if existing is not None:
                return None

        # Lock row does not exist yet; attempt atomic INSERT
        try:
            with self.db_mgr.get_session() as session:
                session.add(
                    DistributedLock(
                        name=name,
                        owner_id=token,
                        expires_at=expires_at,
                        acquired_at=now,
                    )
                )
                session.flush()
                return token
        except (IntegrityError, DatabaseError):
            # Another replica inserted concurrently
            return None

    def renew_sync(self, name: str, owner_token: str, ttl_seconds: int = 300) -> bool:
        now = utc_now()
        expires_at = now + timedelta(seconds=max(1, ttl_seconds))
        with self.db_mgr.get_session() as session:
            stmt = (
                update(DistributedLock)
                .where(
                    and_(
                        DistributedLock.name == name,
                        DistributedLock.owner_id == owner_token,
                    )
                )
                .values(expires_at=expires_at)
            )
            res = session.execute(stmt)
            return bool(res.rowcount and res.rowcount > 0)

    def release_sync(self, name: str, owner_token: str) -> bool:
        with self.db_mgr.get_session() as session:
            deleted = (
                session.query(DistributedLock)
                .filter(
                    DistributedLock.name == name,
                    DistributedLock.owner_id == owner_token,
                )
                .delete(synchronize_session=False)
            )
            return bool(deleted)

    async def try_acquire(
        self,
        name: str,
        ttl_seconds: int = 300,
        owner_token: str | None = None,
    ) -> str | None:
        return await self.db_mgr.run_async(
            self.try_acquire_sync,
            name,
            ttl_seconds,
            owner_token,
        )

    async def renew(self, name: str, owner_token: str, ttl_seconds: int = 300) -> bool:
        return await self.db_mgr.run_async(
            self.renew_sync,
            name,
            owner_token,
            ttl_seconds,
        )

    async def release(self, name: str, owner_token: str) -> bool:
        return await self.db_mgr.run_async(self.release_sync, name, owner_token)

    @asynccontextmanager
    async def hold(self, name: str, ttl_seconds: int = 300) -> AsyncIterator[bool]:
        """Attempt to acquire `name`. Yields True if acquired, False if held by another replica."""
        token = await self.try_acquire(name, ttl_seconds=ttl_seconds)
        if token is None:
            yield False
            return
        try:
            yield True
        finally:
            try:
                await self.release(name, token)
            except Exception:
                pass
