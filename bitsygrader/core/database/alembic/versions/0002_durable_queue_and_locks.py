"""Add durable grading_jobs, lti_grade_outbox, distributed_locks, and wider LTI IDs.

Revision ID: 0002_durable_queue_and_locks
Revises: 0001_initial_schema
Create Date: 2026-12-07
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from bitsygrader.core.models import BaseModel

revision: str = "0002_durable_queue_and_locks"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_TABLES = (
    "grading_jobs",
    "lti_grade_outbox",
    "distributed_locks",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    tables_to_create = [
        BaseModel.metadata.tables[name]
        for name in _NEW_TABLES
        if name in BaseModel.metadata.tables and name not in existing
    ]
    if tables_to_create:
        BaseModel.metadata.create_all(bind=bind, tables=tables_to_create)

    if bind.dialect.name != "sqlite":
        if "courses" in existing:
            op.alter_column(
                "courses",
                "lti_id",
                existing_type=sa.String(64),
                type_=sa.String(256),
                existing_nullable=True,
            )
        if "assignments" in existing:
            op.alter_column(
                "assignments",
                "lti_id",
                existing_type=sa.String(32),
                type_=sa.String(512),
                existing_nullable=True,
            )


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for name in reversed(_NEW_TABLES):
        if name in existing:
            op.drop_table(name)
