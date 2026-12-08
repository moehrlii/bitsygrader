"""Initial BitsyGrader core schema.

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-12-07
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from bitsygrader.core.models import BaseModel

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CORE_TABLE_NAMES = (
    "users",
    "courses",
    "enrollments",
    "assignments",
    "assignment_assets",
    "notebooks",
    "cells",
    "submissions",
    "notebook_submissions",
    "cell_submissions",
    "grades",
    "comments",
)


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    tables_to_create = [
        BaseModel.metadata.tables[name]
        for name in _CORE_TABLE_NAMES
        if name in BaseModel.metadata.tables and name not in existing
    ]
    if tables_to_create:
        BaseModel.metadata.create_all(bind=bind, tables=tables_to_create)


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for name in reversed(_CORE_TABLE_NAMES):
        if name in existing:
            op.drop_table(name)
