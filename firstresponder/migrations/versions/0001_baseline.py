"""Baseline: the 0.1 schema (incidents, timeline, roles).

Revision ID: 0001
Revises:
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("type_slug", sa.String(64), nullable=False),
        sa.Column("severity_slug", sa.String(64), nullable=False),
        sa.Column("status_slug", sa.String(64), nullable=False),
        sa.Column("channel_id", sa.String(32), nullable=True, unique=True),
        sa.Column("channel_name", sa.String(80), nullable=True),
        sa.Column("declared_by", sa.String(32), nullable=False),
        sa.Column("lead_id", sa.String(32), nullable=True),
        sa.Column("current_status", sa.Text, nullable=False),
        sa.Column("next_steps", sa.Text, nullable=False),
        sa.Column("next_update_at", TZ, nullable=True),
        sa.Column("zoom_url", sa.String(500), nullable=True),
        sa.Column("reminder_id", sa.String(64), nullable=True),
        sa.Column("kickoff_ts", sa.String(32), nullable=True),
        sa.Column("update_count", sa.Integer, nullable=False),
        sa.Column("resolution", sa.Text, nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("resolved_at", TZ, nullable=True),
    )
    op.create_table(
        "timeline_events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("at", TZ, nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("actor", sa.String(32), nullable=True),
        sa.Column("text", sa.Text, nullable=False),
    )
    op.create_index("ix_timeline_events_incident_id", "timeline_events", ["incident_id"])
    op.create_table(
        "incident_roles",
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), primary_key=True),
        sa.Column("role_slug", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(32), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("incident_roles")
    op.drop_index("ix_timeline_events_incident_id", "timeline_events")
    op.drop_table("timeline_events")
    op.drop_table("incidents")
