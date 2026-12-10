"""Add order action proposals.

Revision ID: c43c1e2b3001
Revises: b42c1e2b3001
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "c43c1e2b3001"
down_revision = "b42c1e2b3001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_action_proposals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("requester_id", sa.Integer(), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("expected_status", sa.String(24), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING_APPROVAL"),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False),
        sa.ForeignKeyConstraint(["requester_id"], ["users.id"], name="fk_order_action_proposals_requester_id"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name="fk_order_action_proposals_order_id"),
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    op.drop_table("order_action_proposals")
