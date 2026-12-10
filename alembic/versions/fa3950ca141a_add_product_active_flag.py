"""add product active flag

Revision ID: fa3950ca141a
Revises: f201e62c5390
Create Date: 2026-10-16 08:52:55.839096

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'fa3950ca141a'
down_revision: Union[str, Sequence[str], None] = 'f201e62c5390'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        "ALTER TABLE products ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"
    )
    pass


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("products", "is_active")
    pass
