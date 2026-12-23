from __future__ import annotations

import asyncio
import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Awaitable, Callable, Dict, Iterator, Optional, TypeVar

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

from bitsygrader.config.config import BitsyGraderConfig

from ..exceptions import DatabaseError

T = TypeVar("T")


def run_in_db_thread(method: Callable[..., T]) -> Callable[..., Awaitable[T]]:

    @functools.wraps(method)
    async def wrapper(self, *args: Any, **kwargs: Any) -> T:
        return await self.db_mgr.run_async(method, self, *args, **kwargs)

    return wrapper


class DatabaseManager:

    def __init__(self, uri: str, config: Optional[BitsyGraderConfig] = None):
        self.uri: str = uri
        self.engine = None
        self.SessionLocal = None
        self.Session = None
        self.config: Optional[BitsyGraderConfig] = config

        if not uri:
            raise ValueError("Database URI must be provided.")

        self._is_memory_sqlite = (
            self.uri in {"sqlite://", "sqlite:///:memory:"}
            or ":memory:" in self.uri
            or "mode=memory" in self.uri
        )
        self._is_sqlite = self.uri.startswith("sqlite:")
        self._session_lock = threading.RLock()
        self._init_lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None

    def _get_max_workers(self) -> int:
        if self._is_memory_sqlite:
            # StaticPool shares one sqlite3 connection; serialize threadpool access safely
            return 1
        if self.config and getattr(self.config, "database", None) is not None:
            configured = getattr(self.config.database, "thread_pool_workers", 8)
            return max(1, int(configured or 8))
        return 8

    def _ensure_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._get_max_workers(),
                thread_name_prefix="bitsygrader-db",
            )
        return self._executor

    def _init_engine(self) -> None:
        with self._init_lock:
            if self.engine is not None:
                return
            try:
                echo_flag = False
                if self.config and hasattr(self.config, "database") and self.config.database:
                    echo_flag = bool(getattr(self.config.database, "echo", False))

                engine_kwargs: Dict[str, Any] = {
                    "echo": echo_flag,
                    "pool_pre_ping": True,
                }

                if self._is_memory_sqlite:
                    engine_kwargs.update(
                        {
                            "poolclass": StaticPool,
                            "connect_args": {"check_same_thread": False},
                        }
                    )
                elif self._is_sqlite:
                    engine_kwargs.update(
                        {
                            "connect_args": {
                                "check_same_thread": False,
                                "timeout": 30,
                            },
                        }
                    )

                self.engine = create_engine(self.uri, **engine_kwargs)

                if self._is_sqlite:

                    @event.listens_for(self.engine, "connect")
                    def _configure_sqlite_connection(dbapi_conn, _connection_record):
                        cursor = dbapi_conn.cursor()
                        try:
                            cursor.execute("PRAGMA foreign_keys=ON")
                            cursor.execute("PRAGMA busy_timeout=30000")
                            if not self._is_memory_sqlite:
                                cursor.execute("PRAGMA journal_mode=WAL")
                                cursor.execute("PRAGMA synchronous=NORMAL")
                        finally:
                            cursor.close()

                self.SessionLocal = sessionmaker(
                    autocommit=False,
                    autoflush=False,
                    expire_on_commit=False,
                    bind=self.engine,
                )
                self.Session = scoped_session(self.SessionLocal)

                try:
                    from bitsygrader.core.observability import instrument_sqlalchemy

                    instrument_sqlalchemy(self.engine)
                except Exception:
                    pass

            except Exception as e:
                raise DatabaseError(f"Failed to initialize database engine: {e}") from e

    def create_tables(self) -> None:
        if not self.engine:
            self._init_engine()

        try:
            from .migrations import upgrade_database

            upgrade_database(self)
        except Exception as e:
            raise DatabaseError(f"Failed to initialize or migrate database schema: {e}") from e

    @contextmanager
    def get_session(self) -> Iterator[Session]:
        if not self.engine:
            self._init_engine()

        if self._is_memory_sqlite:
            with self._session_lock:
                yield from self._session_scope()
        else:
            yield from self._session_scope()

    def _session_scope(self) -> Iterator[Session]:
        session: Session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except DatabaseError:
            session.rollback()
            raise
        except Exception as e:
            session.rollback()
            raise DatabaseError(f"Database operation failed: {e}") from e
        finally:
            session.close()

    async def run_async(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Execute a synchronous database callable on the dedicated DB thread pool."""
        loop = asyncio.get_running_loop()
        executor = self._ensure_executor()
        bound = functools.partial(func, *args, **kwargs)
        return await loop.run_in_executor(executor, bound)

    async def ping(self) -> None:

        def select_one() -> None:
            if not self.engine:
                self._init_engine()
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))

        await self.run_async(select_one)

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None
        if self.Session is not None:
            try:
                self.Session.remove()
            except Exception:
                pass
        if self.engine:
            self.engine.dispose()
            self.engine = None
            self.SessionLocal = None
            self.Session = None
        else:
            raise DatabaseError("Database engine is not initialized or already closed.")

    def remove_session(self) -> None:
        try:
            if self.Session is not None:
                self.Session.remove()
        except Exception:
            pass
