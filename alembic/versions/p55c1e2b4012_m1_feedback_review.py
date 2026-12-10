"""Add review provenance and append-only review events for M1 feedback."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "p55c1e2b4012"
down_revision = "o54c1e2b4011"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_m1_feedback_review_queue", "m1_feedback_reports",
                    ["organization_id", "review_status", "created_at", "feedback_id"])
    op.create_table(
        "m1_feedback_review_contexts",
        sa.Column("run_id", sa.Integer, sa.ForeignKey("ai_runs.id"), primary_key=True, autoincrement=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "m1_feedback_review_events",
        sa.Column("audit_event_id", sa.BigInteger, primary_key=True),
        sa.Column("feedback_id", sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"), nullable=False),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("previous_status", sa.String(16), nullable=False),
        sa.Column("new_status", sa.String(16), nullable=False),
        sa.Column("reviewer_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("review_reason", sa.Text, nullable=False),
        sa.Column("classification", sa.String(24), nullable=False),
        sa.Column("evidence_references", sa.JSON, nullable=False),
        sa.Column("duplicate_of_feedback_id", sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id")),
        sa.Column("request_id", sa.String(36)),
        sa.Column("created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb"), nullable=False),
        sa.UniqueConstraint("feedback_id", "version", name="uq_m1_feedback_event_version"),
        mysql_charset="utf8mb4",
    )


def downgrade():
    op.drop_table("m1_feedback_review_events")
    op.drop_table("m1_feedback_review_contexts")
    op.drop_index("ix_m1_feedback_review_queue", table_name="m1_feedback_reports")
