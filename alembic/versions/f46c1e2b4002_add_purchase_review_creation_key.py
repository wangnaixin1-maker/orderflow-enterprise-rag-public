"""Idempotent production creation without rewriting legacy review records."""
from alembic import op
import sqlalchemy as sa

revision = "f46c1e2b4002"
down_revision = "e46c1e2b4001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("purchase_order_reviews", sa.Column("creation_key", sa.String(64), nullable=True))
    op.create_unique_constraint("uq_purchase_review_creation_key", "purchase_order_reviews", ["creation_key"])


def downgrade():
    op.drop_constraint("uq_purchase_review_creation_key", "purchase_order_reviews", type_="unique")
    op.drop_column("purchase_order_reviews", "creation_key")
