"""Durable workflow runs: runs are queued in the database and executed by workers.

- events.dispatched_at: when the engine turned the event into queued runs.
  Existing events are marked dispatched, so upgrading never re-runs workflows
  for old events.
- workflow_runs gains the run's pinned definition and context, the next step,
  a lease (owner and expiry) for the worker running it, when it may next run
  (retry backoff), and once_key, which makes once_per_incident race-safe.
- Runs left "running" by an older version cannot be resumed (their definition
  was not stored, and a step may or may not have happened). They become
  "interrupted" and are not run again.

Revision ID: 0010
Revises: 0009
"""
import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("events") as batch:
        batch.add_column(sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_events_dispatched_at", ["dispatched_at"])
    op.execute("UPDATE events SET dispatched_at = occurred_at WHERE dispatched_at IS NULL")

    with op.batch_alter_table("workflow_runs") as batch:
        batch.add_column(sa.Column("definition", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("context", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("next_step", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("available_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("lease_owner", sa.String(80), nullable=True))
        batch.add_column(sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("once_key", sa.String(120), nullable=True))
        batch.create_unique_constraint("uq_workflow_runs_once_key", ["once_key"])
        batch.create_unique_constraint("uq_workflow_runs_event_workflow", ["event_id", "workflow_id"])
        batch.create_index("ix_workflow_runs_status", ["status"])
    op.execute("UPDATE workflow_runs SET status = 'interrupted' WHERE status = 'running'")


def downgrade() -> None:
    op.execute("UPDATE workflow_runs SET status = 'failed' "
               "WHERE status IN ('queued', 'running', 'needs_attention', 'interrupted')")
    with op.batch_alter_table("workflow_runs") as batch:
        batch.drop_index("ix_workflow_runs_status")
        batch.drop_constraint("uq_workflow_runs_event_workflow", type_="unique")
        batch.drop_constraint("uq_workflow_runs_once_key", type_="unique")
        for column in ("once_key", "lease_until", "lease_owner", "available_at", "next_step", "context",
                       "definition"):
            batch.drop_column(column)
    with op.batch_alter_table("events") as batch:
        batch.drop_index("ix_events_dispatched_at")
        batch.drop_column("dispatched_at")
