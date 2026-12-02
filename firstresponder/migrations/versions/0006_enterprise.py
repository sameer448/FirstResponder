"""Private incidents, SSO identities, private-access API keys, audit log, alerts.

Revision ID: 0006
Revises: 0005
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    with op.batch_alter_table("incidents") as batch:
        batch.add_column(sa.Column("is_private", sa.Boolean, nullable=False, server_default=sa.false()))
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("can_read_private", sa.Boolean, nullable=False, server_default=sa.false()))
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("email", sa.String(254), nullable=True))
        batch.add_column(sa.Column("sso_subject", sa.String(255), nullable=True))
        batch.add_column(sa.Column("slack_user_id", sa.String(32), nullable=True))
        batch.create_index("ix_users_email", ["email"])
        batch.create_unique_constraint("uq_users_sso_subject", ["sso_subject"])
    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("at", TZ, nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target", sa.String(200), nullable=False),
        sa.Column("ip", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("detail", sa.JSON, nullable=False),
    )
    for col in ("at", "actor", "action"):
        op.create_index(f"ix_audit_log_{col}", "audit_log", [col])
    op.create_table(
        "alerts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("dedup_key", sa.String(255), nullable=False),
        sa.Column("incident_id", sa.Integer, sa.ForeignKey("incidents.id"), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("received_at", TZ, nullable=False),
    )
    for col in ("source", "dedup_key", "incident_id", "received_at"):
        op.create_index(f"ix_alerts_{col}", "alerts", [col])


def downgrade() -> None:
    for col in ("source", "dedup_key", "incident_id", "received_at"):
        op.drop_index(f"ix_alerts_{col}", "alerts")
    op.drop_table("alerts")
    for col in ("at", "actor", "action"):
        op.drop_index(f"ix_audit_log_{col}", "audit_log")
    op.drop_table("audit_log")
    with op.batch_alter_table("users") as batch:
        batch.drop_constraint("uq_users_sso_subject", type_="unique")
        batch.drop_index("ix_users_email")
        batch.drop_column("slack_user_id")
        batch.drop_column("sso_subject")
        batch.drop_column("email")
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("can_read_private")
    with op.batch_alter_table("incidents") as batch:
        batch.drop_column("is_private")
