"""Add purchase order reviews and their immutable extraction revisions.

Revision ID: a40c1e2b3001
Revises: 8a36c4e5d001
"""

from alembic import op
import sqlalchemy as sa


revision = "a40c1e2b3001"
down_revision = "8a36c4e5d001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "purchase_order_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("document_version_id", sa.Integer(), sa.ForeignKey("document_versions.id"), nullable=False),
        sa.Column("processing_run_id", sa.Integer(), sa.ForeignKey("document_processing_runs.id"), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("semantic_review", sa.JSON(), nullable=False),
        sa.Column("assigned_reviewer_id", sa.Integer(), nullable=True),
        mysql_engine="InnoDB",
    )
    op.create_table(
        "purchase_order_review_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("review_id", sa.Integer(), sa.ForeignKey("purchase_order_reviews.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("extraction", sa.JSON(), nullable=False),
        sa.Column("rule_report", sa.JSON(), nullable=False),
        sa.Column("revised_by", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(24), nullable=True),
        sa.Column("decided_by", sa.Integer(), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("review_id", "revision", name="uq_po_review_revision"),
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    op.drop_table("purchase_order_review_revisions")
    op.drop_table("purchase_order_reviews")
