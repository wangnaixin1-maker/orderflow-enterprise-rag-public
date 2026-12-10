"""Persist trusted conversation scope and interaction summary, not runtime identity."""
from alembic import op
import sqlalchemy as sa
revision='i48c1e2b4005'
down_revision='h47c1e2b4004'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('ai_messages',sa.Column('chat_context',sa.JSON(),nullable=True))

def downgrade():
    op.drop_column('ai_messages','chat_context')
