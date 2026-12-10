"""Add enterprise knowledge spaces and nullable legacy document bindings."""

from alembic import op
import sqlalchemy as sa


revision = "m52c1e2b4009"
down_revision = "l51c1e2b4008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "organizations",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("personal_owner_id", sa.Integer, sa.ForeignKey("users.id")),
        sa.UniqueConstraint("personal_owner_id", name="uq_organizations_personal_owner"),
        sa.UniqueConstraint("id", "personal_owner_id", name="uq_organizations_id_personal_owner"),
    )
    op.create_table(
        "organization_members",
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("role", sa.String(12), nullable=False),
        sa.CheckConstraint("role IN ('ADMIN', 'MEMBER')", name="ck_organization_members_role"),
    )
    op.create_table(
        "knowledge_bases",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("personal_owner_id", sa.Integer),
        sa.UniqueConstraint("organization_id", "id", name="uq_knowledge_bases_org_id"),
        sa.UniqueConstraint("personal_owner_id", name="uq_knowledge_bases_personal_owner"),
        sa.ForeignKeyConstraint(("organization_id", "personal_owner_id"),
                                ("organizations.id", "organizations.personal_owner_id"),
                                name="fk_knowledge_bases_personal_org"),
    )
    op.create_table(
        "knowledge_base_members",
        sa.Column("knowledge_base_id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer, nullable=False),
        sa.Column("role", sa.String(12), nullable=False),
        sa.ForeignKeyConstraint(("organization_id", "knowledge_base_id"),
                                ("knowledge_bases.organization_id", "knowledge_bases.id"),
                                name="fk_knowledge_base_members_org_base"),
        sa.ForeignKeyConstraint(("organization_id", "user_id"),
                                ("organization_members.organization_id", "organization_members.user_id"),
                                name="fk_knowledge_base_members_org_member", ondelete="CASCADE"),
        sa.CheckConstraint("role IN ('OWNER', 'MANAGER', 'EDITOR', 'VIEWER')", name="ck_knowledge_base_members_role"),
    )
    op.create_table(
        "knowledge_access_audit",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("subject_type", sa.String(24), nullable=False),
        sa.Column("subject_id", sa.Integer, nullable=False),
        sa.Column("previous_state", sa.JSON, nullable=False),
        sa.Column("new_state", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_knowledge_access_audit_org_id", "knowledge_access_audit", ["organization_id", "id"])
    with op.batch_alter_table("documents") as batch:
        batch.add_column(sa.Column("knowledge_base_id", sa.Integer, nullable=True))
        batch.create_index("ix_documents_knowledge_base_id", ["knowledge_base_id"])
        batch.create_foreign_key("fk_documents_knowledge_base", "knowledge_bases", ["knowledge_base_id"], ["id"])
        batch.create_check_constraint("ck_documents_knowledge_purpose", "knowledge_base_id IS NULL OR purpose = 'KNOWLEDGE'")


def downgrade():
    with op.batch_alter_table("documents") as batch:
        batch.drop_constraint("ck_documents_knowledge_purpose", type_="check")
        batch.drop_constraint("fk_documents_knowledge_base", type_="foreignkey")
        batch.drop_index("ix_documents_knowledge_base_id")
        batch.drop_column("knowledge_base_id")
    op.drop_table("knowledge_access_audit")
    op.drop_table("knowledge_base_members")
    op.drop_table("knowledge_bases")
    op.drop_table("organization_members")
    op.drop_table("organizations")
