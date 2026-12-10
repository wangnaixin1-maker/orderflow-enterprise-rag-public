"""Record the purchase document and review revision used by an order.

Revision ID: b42c1e2b3001
Revises: a40c1e2b3001
"""

from alembic import op
import sqlalchemy as sa


revision = "b42c1e2b3001"
down_revision = "a40c1e2b3001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("source_document_version_id", sa.Integer(), nullable=True))
    op.add_column("orders", sa.Column("source_review_revision_id", sa.Integer(), nullable=True))
    op.create_unique_constraint("uq_orders_source_document_version_id", "orders", ["source_document_version_id"])
    op.create_foreign_key("fk_orders_source_document_version_id", "orders", "document_versions",
                          ["source_document_version_id"], ["id"])
    op.create_foreign_key("fk_orders_source_review_revision_id", "orders", "purchase_order_review_revisions",
                          ["source_review_revision_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint("fk_orders_source_review_revision_id", "orders", type_="foreignkey")
    op.drop_constraint("fk_orders_source_document_version_id", "orders", type_="foreignkey")
    op.drop_constraint("uq_orders_source_document_version_id", "orders", type_="unique")
    op.drop_column("orders", "source_review_revision_id")
    op.drop_column("orders", "source_document_version_id")
