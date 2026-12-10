"""Organization and knowledge-base data used by the M1 migration."""

import sqlalchemy as sa

from app.models import Bass


class Organization(Bass):
    __tablename__ = "organizations"
    __table_args__ = (
        sa.UniqueConstraint("personal_owner_id", name="uq_organizations_personal_owner"),
        sa.UniqueConstraint("id", "personal_owner_id", name="uq_organizations_id_personal_owner"),
    )

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(100), nullable=False)
    personal_owner_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=True)


class OrganizationMember(Bass):
    __tablename__ = "organization_members"
    __table_args__ = (sa.CheckConstraint("role IN ('ADMIN', 'MEMBER')", name="ck_organization_members_role"),)

    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), primary_key=True)
    user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), primary_key=True)
    role = sa.Column(sa.String(12), nullable=False)


class KnowledgeBase(Bass):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        sa.UniqueConstraint("organization_id", "id", name="uq_knowledge_bases_org_id"),
        sa.UniqueConstraint("personal_owner_id", name="uq_knowledge_bases_personal_owner"),
        sa.ForeignKeyConstraint(("organization_id", "personal_owner_id"),
                                ("organizations.id", "organizations.personal_owner_id"),
                                name="fk_knowledge_bases_personal_org"),
    )

    id = sa.Column(sa.Integer, primary_key=True)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    name = sa.Column(sa.String(100), nullable=False)
    personal_owner_id = sa.Column(sa.Integer, nullable=True)


class KnowledgeBaseMember(Bass):
    __tablename__ = "knowledge_base_members"
    __table_args__ = (
        sa.ForeignKeyConstraint(("organization_id", "knowledge_base_id"),
                                ("knowledge_bases.organization_id", "knowledge_bases.id"),
                                name="fk_knowledge_base_members_org_base"),
        sa.ForeignKeyConstraint(("organization_id", "user_id"),
                                ("organization_members.organization_id", "organization_members.user_id"),
                                name="fk_knowledge_base_members_org_member", ondelete="CASCADE"),
        sa.CheckConstraint("role IN ('OWNER', 'MANAGER', 'EDITOR', 'VIEWER')", name="ck_knowledge_base_members_role"),
    )

    knowledge_base_id = sa.Column(sa.Integer, primary_key=True)
    user_id = sa.Column(sa.Integer, primary_key=True)
    organization_id = sa.Column(sa.Integer, nullable=False)
    role = sa.Column(sa.String(12), nullable=False)


class KnowledgeAccessAudit(Bass):
    __tablename__ = "knowledge_access_audit"
    __table_args__ = (sa.Index("ix_knowledge_access_audit_org_id", "organization_id", "id"),)

    id = sa.Column(sa.Integer, primary_key=True)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    actor_user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=True)
    action = sa.Column(sa.String(40), nullable=False)
    subject_type = sa.Column(sa.String(24), nullable=False)
    subject_id = sa.Column(sa.Integer, nullable=False)
    previous_state = sa.Column(sa.JSON, nullable=False)
    new_state = sa.Column(sa.JSON, nullable=False)
    created_at = sa.Column(sa.DateTime, nullable=False, server_default=sa.func.now())


# The migration adds the column. Keeping this projection separate lets the legacy
# Document mapper run against both the parent schema and the upgraded schema.
knowledge_documents = sa.table(
    "documents", sa.column("id", sa.Integer), sa.column("user_id", sa.Integer),
    sa.column("purpose", sa.String), sa.column("knowledge_base_id", sa.Integer),
)
