"""Add nullable request identity fields for AI runs.

Revision ID: 8a36c4e5d001
Revises: 6d35a1e2b003
"""
from alembic import op
import sqlalchemy as sa

revision = '8a36c4e5d001'
down_revision = '6d35a1e2b003'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ai_runs', sa.Column('request_key', sa.String(length=36), nullable=True))
    op.add_column('ai_runs', sa.Column('request_fingerprint', sa.String(length=64), nullable=True))
    op.create_unique_constraint('uq_ai_runs_conversation_request_key', 'ai_runs',
                                ['conversation_id', 'request_key'])


def downgrade():
    op.drop_constraint('uq_ai_runs_conversation_request_key', 'ai_runs', type_='unique')
    op.drop_column('ai_runs', 'request_fingerprint')
    op.drop_column('ai_runs', 'request_key')
