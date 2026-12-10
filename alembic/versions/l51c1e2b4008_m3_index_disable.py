"""Add SQL records for disabling documents and published generations."""

from alembic import op
import sqlalchemy as sa


revision = "l51c1e2b4008"
down_revision = "k50c1e2b4007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m3_index_disabled_documents",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("documents.id"), primary_key=True, autoincrement=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("disabled_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "m3_index_disabled_generations",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("document_index_runs.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("disabled_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("m3_index_disabled_generations")
    op.drop_table("m3_index_disabled_documents")
