"""Add order report requests and their durable dispatch intent.

Revision ID: d45c1e2b3001
Revises: c43c1e2b3001
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "d45c1e2b3001"
down_revision = "c43c1e2b3001"
branch_labels = None
depends_on = None
UTC_DATETIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")


def upgrade() -> None:
    op.create_table(
        "order_report_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("requester_id", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("filters", sa.JSON(), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("execution_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("file_path", sa.String(255), nullable=True),
        sa.Column("file_sha256", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", UTC_DATETIME, nullable=False),
        sa.Column("started_at", UTC_DATETIME, nullable=True),
        sa.Column("finished_at", UTC_DATETIME, nullable=True),
        sa.ForeignKeyConstraint(["requester_id"], ["users.id"], name="fk_order_report_runs_requester_id"),
        sa.UniqueConstraint("requester_id", "request_key", name="uq_order_report_runs_request"),
        sa.UniqueConstraint("task_id", name="uq_order_report_runs_task_id"),
        mysql_engine="InnoDB",
    )
    op.create_table(
        "order_report_dispatches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("report_run_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", UTC_DATETIME, nullable=False),
        sa.Column("last_attempt_at", UTC_DATETIME, nullable=True),
        sa.Column("next_attempt_at", UTC_DATETIME, nullable=True),
        sa.Column("published_at", UTC_DATETIME, nullable=True),
        sa.ForeignKeyConstraint(["report_run_id"], ["order_report_runs.id"], name="fk_order_report_dispatches_run"),
        sa.UniqueConstraint("report_run_id", name="uq_order_report_dispatches_run"),
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    op.drop_table("order_report_dispatches")
    op.drop_table("order_report_runs")
