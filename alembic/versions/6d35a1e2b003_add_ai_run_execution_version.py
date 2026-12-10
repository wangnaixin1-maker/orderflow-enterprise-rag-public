"""Add the execution version used to protect AI run completion and recovery.

Revision ID: 6d35a1e2b003
Revises: c7caa1a199c9
"""
from alembic import op
import sqlalchemy as sa

revision = '6d35a1e2b003'
down_revision = 'c7caa1a199c9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ai_runs', sa.Column('execution_version', sa.Integer(), nullable=False,
                                      server_default=sa.text('1')))


def downgrade():
    op.drop_column('ai_runs', 'execution_version')
