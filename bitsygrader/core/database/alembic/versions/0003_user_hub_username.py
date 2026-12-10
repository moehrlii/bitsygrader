"""Add hub_username column to users for decoupled Z2JH / LTI identity linking.

Revision ID: 0003_user_hub_username
Revises: 0002_durable_queue_and_locks
Create Date: 2026-12-08
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_user_hub_username"
down_revision: Union[str, None] = "0002_durable_queue_and_locks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "users" not in set(inspector.get_table_names()):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("users")}
    if "hub_username" not in existing_cols:
        op.add_column("users", sa.Column("hub_username", sa.String(128), nullable=True))

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")}
    if "ix_users_hub_username" not in existing_indexes:
        op.create_index("ix_users_hub_username", "users", ["hub_username"], unique=True)
    if "ix_users_lms_user_id" not in existing_indexes:
        op.create_index("ix_users_lms_user_id", "users", ["lms_user_id"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "users" not in set(inspector.get_table_names()):
        return

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")}
    if "ix_users_hub_username" in existing_indexes:
        op.drop_index("ix_users_hub_username", table_name="users")
    if "ix_users_lms_user_id" in existing_indexes:
        op.drop_index("ix_users_lms_user_id", table_name="users")

    existing_cols = {col["name"] for col in inspector.get_columns("users")}
    if "hub_username" in existing_cols:
        with op.batch_alter_table("users") as batch_op:
            batch_op.drop_column("hub_username")
