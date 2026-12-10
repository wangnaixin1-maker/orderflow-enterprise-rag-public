"""Persist the original authorized chat evidence with its assistant answer."""
from alembic import op
import sqlalchemy as sa

revision='h47c1e2b4004'
down_revision='g46c1e2b4003'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('ai_messages',sa.Column('knowledge_results',sa.JSON(),nullable=True))

def downgrade():
    op.drop_column('ai_messages','knowledge_results')
