"""Bind M1 index intents and knowledge conversations to an organization."""

from alembic import op
import sqlalchemy as sa


revision = "n53c1e2b4010"
down_revision = "m52c1e2b4009"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m1_index_scopes",
        sa.Column("request_id", sa.Integer, sa.ForeignKey("m3_index_requests.id"), primary_key=True, autoincrement=False),
        sa.Column("organization_id", sa.Integer, nullable=False),
        sa.Column("knowledge_base_id", sa.Integer, nullable=False),
        sa.Column("document_id", sa.Integer, sa.ForeignKey("documents.id"), nullable=False),
        sa.ForeignKeyConstraint(("organization_id", "knowledge_base_id"),
                                ("knowledge_bases.organization_id", "knowledge_bases.id"),
                                name="fk_m1_index_scopes_org_base"),
    )
    op.create_table(
        "m1_conversation_scopes",
        sa.Column("conversation_id", sa.Integer, sa.ForeignKey("ai_conversations.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
    )


def downgrade():
    op.drop_table("m1_conversation_scopes")
    op.drop_table("m1_index_scopes")
