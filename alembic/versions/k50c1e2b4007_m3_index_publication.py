"""Add isolated M3 verification receipts and version publication pointers."""

from alembic import op
import sqlalchemy as sa


revision = "k50c1e2b4007"
down_revision = "j49c1e2b4006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m3_index_manifests",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("document_index_runs.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "m3_index_publications",
        sa.Column("version_id", sa.Integer(), sa.ForeignKey("document_versions.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("m3_index_manifests.run_id"), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
    )


def downgrade():
    op.drop_table("m3_index_publications")
    op.drop_table("m3_index_manifests")
