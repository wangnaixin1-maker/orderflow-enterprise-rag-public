"""Add M1 feedback intake and durable links to committed answer traces."""

from alembic import op
import sqlalchemy as sa


revision = "o54c1e2b4011"
down_revision = "n53c1e2b4010"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m1_feedback_trace_links",
        sa.Column("run_id", sa.Integer, sa.ForeignKey("ai_runs.id"), primary_key=True, autoincrement=False),
        sa.Column("trace_id", sa.String(32), nullable=False, unique=True),
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "m1_feedback_reports",
        sa.Column("feedback_id", sa.String(32), primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("reporter_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("feedback_type", sa.String(24), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("conversation_id", sa.Integer, sa.ForeignKey("ai_conversations.id")),
        sa.Column("request_id", sa.String(36)),
        sa.Column("linked_run_id", sa.Integer, sa.ForeignKey("ai_runs.id")),
        sa.Column("answer_message_id", sa.Integer, sa.ForeignKey("ai_messages.id")),
        sa.Column("reported_trace_id", sa.String(32)),
        sa.Column("trace_id", sa.String(32), sa.ForeignKey("m1_feedback_trace_links.trace_id")),
        sa.Column("eval_run_id", sa.String(32)),
        sa.Column("case_id", sa.String(128)),
        sa.Column("link_status", sa.String(24), nullable=False),
        sa.Column("review_status", sa.String(16), nullable=False, server_default="NEW"),
        sa.Column("duplicate_key", sa.String(64), nullable=False),
        sa.Column("duplicate_of_id", sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id")),
        sa.Column("created_at", sa.DateTime, nullable=False),
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_m1_feedback_dedupe", "m1_feedback_reports",
                    ["organization_id", "reporter_user_id", "duplicate_key"])


def downgrade():
    op.drop_table("m1_feedback_reports")
    op.drop_table("m1_feedback_trace_links")
