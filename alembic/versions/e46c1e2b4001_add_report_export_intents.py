"""Human-confirmed report export intents; no changes to existing report states."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "e46c1e2b4001"
down_revision = "d45c1e2b3001"
branch_labels = None
depends_on = None


def upgrade():
    utc = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")
    op.create_table(
        "order_report_intents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("requester_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("ai_run_id", sa.Integer(), sa.ForeignKey("ai_runs.id"), nullable=False),
        sa.Column("model_call_count", sa.Integer(), nullable=False),
        sa.Column("tool_call_index", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("filters", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), server_default="PENDING_CONFIRMATION", nullable=False),
        sa.Column("report_run_id", sa.Integer(), sa.ForeignKey("order_report_runs.id"), nullable=True),
        sa.Column("created_at", utc, nullable=False),
        sa.Column("expires_at", utc, nullable=False),
        sa.Column("decided_at", utc, nullable=True),
        sa.UniqueConstraint("requester_id", "request_key", name="uq_report_intents_request"),
        sa.UniqueConstraint("report_run_id", name="uq_report_intents_run"),
    )


def downgrade():
    op.drop_table("order_report_intents")
