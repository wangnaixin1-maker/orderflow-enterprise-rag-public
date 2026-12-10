"""Add isolated M3 index lifecycle records.

Revision ID: j49c1e2b4006
Revises: i48c1e2b4005
"""

from alembic import op
import sqlalchemy as sa


revision = "j49c1e2b4006"
down_revision = "i48c1e2b4005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m3_index_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("version_id", sa.Integer(), sa.ForeignKey("document_versions.id"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("document_processing_runs.id"), nullable=False),
        sa.Column("source_path", sa.String(500), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("intent_key", sa.String(64), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=False),
        sa.Column("profile_sha256", sa.String(64), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("current_run_id", sa.Integer(), sa.ForeignKey("document_index_runs.id"), nullable=True),
        sa.UniqueConstraint("version_id", "intent_key", name="uq_m3_version_intent"),
    )
    op.create_index("ix_m3_request_version", "m3_index_requests", ["version_id", "id"])
    op.create_table(
        "m3_index_dispatches",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("document_index_runs.id"), primary_key=True,
                  autoincrement=False),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("m3_index_requests.id"), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("send_count", sa.Integer(), nullable=False),
        sa.Column("send_token", sa.String(32), nullable=True),
        sa.Column("due_at", sa.DateTime(), nullable=True),
        sa.Column("execution_token", sa.String(32), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(48), nullable=True),
        sa.UniqueConstraint("request_id", "attempt", name="uq_m3_request_attempt"),
    )
    op.create_index("ix_m3_dispatch_due", "m3_index_dispatches", ["state", "due_at", "run_id"])
    op.create_index("ix_m3_dispatch_lease", "m3_index_dispatches", ["state", "lease_until", "run_id"])


def downgrade():
    op.drop_index("ix_m3_dispatch_lease", table_name="m3_index_dispatches")
    op.drop_index("ix_m3_dispatch_due", table_name="m3_index_dispatches")
    op.drop_table("m3_index_dispatches")
    op.drop_index("ix_m3_request_version", table_name="m3_index_requests")
    op.drop_table("m3_index_requests")
