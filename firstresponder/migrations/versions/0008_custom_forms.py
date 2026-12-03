"""Custom forms: requests to fill one in, and submissions.

Revision ID: 0008
Revises: 0007
"""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "form_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("form_id", sa.String(64), nullable=False),
        sa.Column("assignee", sa.String(64), nullable=True),
        sa.Column("requested_by", sa.String(64), nullable=True),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("due_at", TZ, nullable=True),
        sa.Column("message_ts", sa.String(32), nullable=True),
        sa.Column("reminded_at", TZ, nullable=True),
        sa.Column("fulfilled_at", TZ, nullable=True),
        sa.Column("fulfilled_by", sa.String(64), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
    )
    op.create_index("ix_form_requests_incident_id", "form_requests", ["incident_id"])
    op.create_table(
        "form_submissions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("form_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("answers", sa.JSON, nullable=False),
        sa.Column("request_id", sa.Integer, sa.ForeignKey("form_requests.id"), nullable=True),
        sa.Column("submitted_at", TZ, nullable=False),
    )
    op.create_index("ix_form_submissions_incident_id", "form_submissions", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_form_submissions_incident_id", "form_submissions")
    op.drop_table("form_submissions")
    op.drop_index("ix_form_requests_incident_id", "form_requests")
    op.drop_table("form_requests")
