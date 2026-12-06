"""Runbooks: tasks remember the runbook (and section) they came from.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("runbook", sa.String(64), nullable=True))
        batch.add_column(sa.Column("section", sa.String(80), nullable=True))
        batch.create_index("ix_tasks_runbook", ["runbook"])


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.drop_index("ix_tasks_runbook")
        batch.drop_column("section")
        batch.drop_column("runbook")
