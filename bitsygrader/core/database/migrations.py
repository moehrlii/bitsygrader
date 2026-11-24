from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.config import Config
from sqlalchemy import text

if TYPE_CHECKING:
    from .connection import DatabaseManager

logger = logging.getLogger(__name__)

_PROCESS_MIGRATION_LOCK = threading.Lock()
_ALEMBIC_DIR = Path(__file__).with_name("alembic")
# Key for PostgreSQL advisory lock during schema migrations
_PG_MIGRATION_LOCK_KEY = 7182930451238941


def build_alembic_config(db_uri: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(_ALEMBIC_DIR))

    cfg.set_main_option("sqlalchemy.url", db_uri.replace("%", "%%"))
    return cfg


def upgrade_database(db_mgr: "DatabaseManager", revision: str = "head") -> None:
    if not db_mgr.engine:
        db_mgr._init_engine()

    alembic_cfg = build_alembic_config(db_mgr.uri)

    with _PROCESS_MIGRATION_LOCK:
        with db_mgr.engine.begin() as conn:
            is_postgres = conn.dialect.name == "postgresql"
            if is_postgres:
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _PG_MIGRATION_LOCK_KEY},
                )

            alembic_cfg.attributes["connection"] = conn
            command.upgrade(alembic_cfg, revision)
            logger.debug("Database schema migrated to revision '%s'", revision)
