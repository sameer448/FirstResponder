"""Retrospectives and their responses.

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "retros",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("facilitator", sa.String(64), nullable=True),
        sa.Column("started_by", sa.String(64), nullable=True),
        sa.Column("started_at", TZ, nullable=True),
        sa.Column("due_at", TZ, nullable=True),
        sa.Column("reminded_at", TZ, nullable=True),
        sa.Column("closed_at", TZ, nullable=True),
        sa.Column("skipped_reason", sa.Text, nullable=False),
        sa.Column("card_ts", sa.String(32), nullable=True),
        sa.Column("summary", sa.JSON, nullable=False),
        sa.Column("created_at", TZ, nullable=False),
    )
    op.create_table(
        "retro_responses",
        sa.Column("retro_id", sa.Integer, sa.ForeignKey("retros.id"), primary_key=True),
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("answers", sa.JSON, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("retro_responses")
    op.drop_table("retros")
