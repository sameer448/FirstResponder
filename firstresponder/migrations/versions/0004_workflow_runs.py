"""Workflow run log; wider timeline actor (fits "workflow:<id>").

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workflow_id", sa.String(64), nullable=False),
        sa.Column("trigger", sa.String(64), nullable=False),
        sa.Column("event_id", sa.Integer, sa.ForeignKey("events.id"), nullable=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=True),
        sa.Column("actor", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("steps", sa.JSON, nullable=False),
        sa.Column("started_at", TZ, nullable=False),
        sa.Column("finished_at", TZ, nullable=True),
    )
    op.create_index("ix_workflow_runs_workflow_id", "workflow_runs", ["workflow_id"])
    op.create_index("ix_workflow_runs_incident_id", "workflow_runs", ["incident_id"])
    with op.batch_alter_table("timeline_events") as batch:
        batch.alter_column("actor", existing_type=sa.String(32), type_=sa.String(64), existing_nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("timeline_events") as batch:
        batch.alter_column("actor", existing_type=sa.String(64), type_=sa.String(32), existing_nullable=True)
    op.drop_index("ix_workflow_runs_incident_id", "workflow_runs")
    op.drop_index("ix_workflow_runs_workflow_id", "workflow_runs")
    op.drop_table("workflow_runs")
