"""Preview and apply the legacy knowledge document backfill on an explicit database."""

from collections import defaultdict
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.m1_knowledge_models import (
    KnowledgeAccessAudit,
    KnowledgeBase,
    KnowledgeBaseMember,
    Organization,
    OrganizationMember,
    knowledge_documents,
)
from app.models import User


@dataclass(frozen=True)
class PrivateSpace:
    organization_id: int | None = None
    knowledge_base_id: int | None = None
    has_organization_member: bool = False
    has_knowledge_base_member: bool = False
    conflict: str | None = None

    @property
    def ready(self):
        return self.has_organization_member and self.has_knowledge_base_member


def _private_space(session, owner_id, *, lock=False):
    query = sa.select(Organization.id).where(Organization.personal_owner_id == owner_id)
    organization_id = session.scalar(query.with_for_update() if lock else query)
    if organization_id is None:
        return PrivateSpace()

    org_members = session.execute(sa.select(OrganizationMember.user_id, OrganizationMember.role)
                                  .where(OrganizationMember.organization_id == organization_id)).all()
    if org_members not in ([], [(owner_id, "ADMIN")]):
        return PrivateSpace(organization_id=organization_id, conflict="UNEXPECTED_PERSONAL_ORGANIZATION_MEMBERS")

    bases = session.execute(sa.select(KnowledgeBase.id, KnowledgeBase.personal_owner_id)
                             .where(KnowledgeBase.organization_id == organization_id)).all()
    if not bases:
        return PrivateSpace(organization_id=organization_id, has_organization_member=bool(org_members))
    if len(bases) != 1 or bases[0].personal_owner_id != owner_id:
        return PrivateSpace(organization_id=organization_id, conflict="UNEXPECTED_PERSONAL_KNOWLEDGE_BASES")

    base_id = bases[0].id
    base_members = session.execute(sa.select(KnowledgeBaseMember.user_id, KnowledgeBaseMember.role)
                                   .where(KnowledgeBaseMember.knowledge_base_id == base_id)).all()
    if base_members not in ([], [(owner_id, "OWNER")]):
        return PrivateSpace(organization_id, base_id, conflict="UNEXPECTED_PERSONAL_KNOWLEDGE_BASE_MEMBERS")
    return PrivateSpace(organization_id, base_id, bool(org_members), bool(base_members))


def _decision(row, space):
    if space is None:
        return "BLOCKED", "MISSING_OWNER"
    if row.purpose != "KNOWLEDGE":
        return "BLOCKED", "INVALID_KNOWLEDGE_PURPOSE"
    if space.conflict:
        return "BLOCKED", space.conflict
    if row.knowledge_base_id is not None and row.knowledge_base_id != space.knowledge_base_id:
        return "BLOCKED", "DOCUMENT_ALREADY_ASSIGNED_ELSEWHERE"
    if row.knowledge_base_id is None:
        return "PLANNED", "ASSIGN_PRIVATE_KNOWLEDGE_BASE"
    if not space.ready:
        return "PLANNED", "COMPLETE_PERSONAL_MEMBERSHIP"
    return "ALREADY_MIGRATED", None


def preview_private_backfill(session):
    """Return per-document decisions using only existing IDs and read operations."""
    docs = knowledge_documents
    with session.no_autoflush:
        rows = session.execute(sa.select(docs).where(docs.c.purpose == "KNOWLEDGE").order_by(docs.c.id)).all()
        spaces = {}
        preview = []
        for row in rows:
            if row.user_id not in spaces:
                owner_id = session.scalar(sa.select(User.id).where(User.id == row.user_id))
                spaces[row.user_id] = _private_space(session, owner_id) if owner_id is not None else None
            space = spaces[row.user_id]
            status, reason = _decision(row, space)
            preview.append({"document_id": row.id, "owner_id": row.user_id, "knowledge_base_id": row.knowledge_base_id,
                            "target_knowledge_base_id": space.knowledge_base_id if space and status != "BLOCKED" else None,
                            "status": status, "reason": reason})
    return preview


def _complete_private_space(session, owner_id, space):
    org_id, base_id = space.organization_id, space.knowledge_base_id
    if org_id is None:
        organization = Organization(name="个人空间", personal_owner_id=owner_id)
        session.add(organization)
        session.flush()
        org_id = organization.id
    if not space.has_organization_member:
        session.add(OrganizationMember(organization_id=org_id, user_id=owner_id, role="ADMIN"))
        session.flush()
    if base_id is None:
        base = KnowledgeBase(organization_id=org_id, name="私有知识库", personal_owner_id=owner_id)
        session.add(base)
        session.flush()
        base_id = base.id
    if not space.has_knowledge_base_member:
        session.add(KnowledgeBaseMember(organization_id=org_id, knowledge_base_id=base_id, user_id=owner_id,
                                        role="OWNER"))
    if not space.ready:
        session.add(KnowledgeAccessAudit(organization_id=org_id, action="PROVISION_PRIVATE_SPACE",
                                        subject_type="KNOWLEDGE_BASE", subject_id=base_id,
                                        previous_state={"organization_id": space.organization_id,
                                                        "knowledge_base_id": space.knowledge_base_id,
                                                        "organization_member": space.has_organization_member,
                                                        "knowledge_base_member": space.has_knowledge_base_member},
                                        new_state={"organization_id": org_id, "knowledge_base_id": base_id,
                                                   "owner_id": owner_id, "organization_role": "ADMIN",
                                                   "knowledge_base_role": "OWNER"}))
    return org_id, base_id


def _backfill_owner(session, owner_id, document_ids):
    owner = session.scalar(sa.select(User.id).where(User.id == owner_id).with_for_update())
    if owner is None:
        return 0, 0
    # Serialize the first provision on the owner row and use the organization
    # lock once the personal organization exists.
    space = _private_space(session, owner_id, lock=True)
    docs = knowledge_documents
    rows = session.execute(sa.select(docs).where(docs.c.user_id == owner_id, docs.c.id.in_(document_ids))
                           .order_by(docs.c.id).with_for_update()).all()
    planned = [row for row in rows if _decision(row, space)[0] == "PLANNED"]
    if not planned:
        return 0, 0
    org_id, base_id = _complete_private_space(session, owner_id, space)
    assigned = [row.id for row in planned if row.knowledge_base_id is None]
    if assigned:
        session.execute(sa.update(docs).where(docs.c.id.in_(assigned)).values(knowledge_base_id=base_id))
        session.add_all(KnowledgeAccessAudit(organization_id=org_id, action="ASSIGN_PRIVATE_DOCUMENT",
                                             subject_type="DOCUMENT", subject_id=document_id,
                                             previous_state={"knowledge_base_id": None},
                                             new_state={"knowledge_base_id": base_id}) for document_id in assigned)
    return int(not space.ready), len(assigned)


def backfill_private_knowledge(engine):
    """Apply current eligible decisions in per-owner transactions and report the final state."""
    with Session(engine) as session:
        assignments = preview_private_backfill(session)
    owners = defaultdict(list)
    for row in assignments:
        if row["status"] == "PLANNED":
            owners[row["owner_id"]].append(row["document_id"])

    spaces, documents = 0, 0
    writer = engine.execution_options(isolation_level="READ COMMITTED") if engine.dialect.name == "mysql" else engine
    for owner_id, document_ids in sorted(owners.items()):
        with Session(writer) as session, session.begin():
            completed, assigned = _backfill_owner(session, owner_id, document_ids)
        spaces += completed
        documents += assigned
    with Session(engine) as session:
        return {"completed_spaces": spaces, "assigned_documents": documents,
                "documents": preview_private_backfill(session)}
