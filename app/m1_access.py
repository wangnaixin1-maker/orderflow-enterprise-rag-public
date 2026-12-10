"""Resolve organization and knowledge-base access from authenticated identity."""

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import Column, ForeignKey, ForeignKeyConstraint, Integer, and_, or_, select

from app.document_models import Document
from app.m1_knowledge_models import (
    KnowledgeAccessAudit, KnowledgeBase, KnowledgeBaseMember, Organization, OrganizationMember, knowledge_documents,
)
from app.m3_index_models import IndexDisabledDocument
from app.models import Bass, User


class IndexScope(Bass):
    __tablename__ = "m1_index_scopes"
    __table_args__ = (ForeignKeyConstraint(("organization_id", "knowledge_base_id"),
                                           ("knowledge_bases.organization_id", "knowledge_bases.id"),
                                           name="fk_m1_index_scopes_org_base"),)
    request_id = Column(Integer, ForeignKey("m3_index_requests.id"), primary_key=True, autoincrement=False)
    organization_id = Column(Integer, nullable=False)
    knowledge_base_id = Column(Integer, nullable=False)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False)


class ConversationScope(Bass):
    __tablename__ = "m1_conversation_scopes"
    conversation_id = Column(Integer, ForeignKey("ai_conversations.id"), primary_key=True, autoincrement=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)


READ = frozenset({"OWNER", "MANAGER", "EDITOR", "VIEWER"})
WRITE = READ - {"VIEWER"}
DISABLE = frozenset({"OWNER", "MANAGER"})
MANAGED_ROLES = frozenset({"EDITOR", "VIEWER"})


@dataclass(frozen=True)
class SearchScope:
    user_id: int
    organization_id: int
    knowledge_base_ids: frozenset[int]
    document_id: int | None = None


def not_found():
    return HTTPException(404, "NOT_FOUND")


def organization_for(session, user_id, organization_id, *, lock=False):
    if organization_id is None:
        organization_id = session.scalar(select(Organization.id).where(Organization.personal_owner_id == user_id))
    if organization_id is None:
        raise not_found()
    org = session.get(Organization, organization_id, with_for_update=lock, populate_existing=True)
    if org is None or org.personal_owner_id not in (None, user_id):
        raise not_found()
    member = session.get(OrganizationMember, (org.id, user_id), populate_existing=True)
    if member is None or member.role not in {"ADMIN", "MEMBER"}:
        raise not_found()
    return org, member


def require_organization_admin(session, user_id, org_id, *, lock=False):
    org, membership = organization_for(session, user_id, org_id, lock=lock)
    if membership.role != "ADMIN":
        raise HTTPException(403, "ROLE_REQUIRED")
    return org


def _roles(session, org, user_id):
    memberships = session.execute(select(KnowledgeBase.id, KnowledgeBaseMember.role).join(
        KnowledgeBaseMember, and_(KnowledgeBaseMember.knowledge_base_id == KnowledgeBase.id,
                                  KnowledgeBaseMember.organization_id == KnowledgeBase.organization_id),
    ).where(KnowledgeBase.organization_id == org.id, KnowledgeBaseMember.user_id == user_id,
            KnowledgeBaseMember.role.in_(READ), KnowledgeBase.personal_owner_id == org.personal_owner_id)).all()
    return dict(memberships)


def resolve_search_scope(session, authenticated_user_id, organization_id, *, knowledge_base_ids=None, document_id=None):
    org, _ = organization_for(session, authenticated_user_id, organization_id)
    readable = frozenset(_roles(session, org, authenticated_user_id))
    selected = readable if knowledge_base_ids is None else frozenset(knowledge_base_ids)
    if not selected <= readable:
        raise not_found()
    if document_id is not None:
        row = document_binding(session, document_id)
        if row is None or row.organization_id != org.id or row.knowledge_base_id not in selected or row.disabled:
            raise not_found()
        selected = frozenset({row.knowledge_base_id})
    return SearchScope(authenticated_user_id, org.id, selected, document_id)


def _document_bindings():
    docs = knowledge_documents
    return (select(docs.c.id.label("document_id"), docs.c.user_id, docs.c.knowledge_base_id,
                   KnowledgeBase.organization_id, IndexDisabledDocument.document_id.is_not(None).label("disabled"))
            .select_from(docs.join(KnowledgeBase, docs.c.knowledge_base_id == KnowledgeBase.id)
                         .outerjoin(IndexDisabledDocument, IndexDisabledDocument.document_id == docs.c.id))
            .where(docs.c.purpose == "KNOWLEDGE"))


def document_binding(session, document_id):
    return session.execute(_document_bindings().where(knowledge_documents.c.id == document_id)).one_or_none()


def scope_documents(session, scope, *, include_disabled=False):
    org, _ = organization_for(session, scope.user_id, scope.organization_id)
    roles = _roles(session, org, scope.user_id)
    readable = scope.knowledge_base_ids.intersection(roles)
    visible = IndexDisabledDocument.document_id.is_(None)
    if include_disabled:
        manageable = {library for library, role in roles.items() if role in DISABLE}
        visible = or_(visible, KnowledgeBase.id.in_(manageable))
    query = _document_bindings().where(KnowledgeBase.organization_id == scope.organization_id,
                                       KnowledgeBase.id.in_(readable), visible)
    if scope.document_id is not None:
        query = query.where(knowledge_documents.c.id == scope.document_id)
    return session.execute(query).all()


def require_library(session, org, user_id, library_id, roles=READ):
    role = _roles(session, org, user_id).get(library_id)
    if role is None:
        raise not_found()
    if role not in roles:
        raise HTTPException(403, "ROLE_REQUIRED")
    return role


def require_document(session, org, user_id, document_id, *, roles=READ, lock=False):
    binding = document_binding(session, document_id)
    if binding is None or binding.organization_id != org.id or binding.disabled:
        raise not_found()
    require_library(session, org, user_id, binding.knowledge_base_id, roles)
    if lock:
        session.get(Document, document_id, with_for_update=True)
        binding = document_binding(session, document_id)
        if binding is None or binding.organization_id != org.id or binding.disabled:
            raise not_found()
        require_library(session, org, user_id, binding.knowledge_base_id, roles)
    return binding


def audit(session, org_id, actor, action, subject, subject_id, previous, current):
    session.add(KnowledgeAccessAudit(organization_id=org_id, actor_user_id=actor, action=action,
                                     subject_type=subject, subject_id=subject_id,
                                     previous_state=previous, new_state=current))


def _team_only(org):
    if org.personal_owner_id is not None:
        raise HTTPException(403, "PRIVATE_SPACE")


def _other_owner(session, library_id, user_id):
    return session.scalar(select(KnowledgeBaseMember.user_id).where(KnowledgeBaseMember.knowledge_base_id == library_id,
                          KnowledgeBaseMember.role == "OWNER", KnowledgeBaseMember.user_id != user_id).limit(1))


def create_organization(session, actor, name):
    org = Organization(name=name)
    session.add(org)
    session.flush()
    session.add(OrganizationMember(organization_id=org.id, user_id=actor, role="ADMIN"))
    audit(session, org.id, actor, "CREATE_ORGANIZATION", "ORGANIZATION", org.id, {}, {"admin_id": actor})
    return org.id


def create_library(session, actor, org_id, name):
    org, member = organization_for(session, actor, org_id, lock=True)
    _team_only(org)
    if member.role != "ADMIN":
        raise HTTPException(403, "ROLE_REQUIRED")
    library = KnowledgeBase(organization_id=org.id, name=name)
    session.add(library)
    session.flush()
    session.add(KnowledgeBaseMember(organization_id=org.id, knowledge_base_id=library.id, user_id=actor, role="OWNER"))
    audit(session, org.id, actor, "CREATE_KNOWLEDGE_BASE", "KNOWLEDGE_BASE", library.id, {}, {"owner_id": actor})
    return library.id


def set_organization_member(session, actor, org_id, target, role):
    org, actor_membership = organization_for(session, actor, org_id, lock=True)
    _team_only(org)
    if actor_membership.role != "ADMIN":
        raise HTTPException(403, "ROLE_REQUIRED")
    if session.get(User, target) is None:
        raise not_found()
    member = session.get(OrganizationMember, (org_id, target))
    old = member.role if member else None
    if old == role:
        return
    if old == "ADMIN" and role != "ADMIN":
        others = session.scalar(select(OrganizationMember.user_id).where(OrganizationMember.role == "ADMIN",
                                OrganizationMember.organization_id == org_id, OrganizationMember.user_id != target).limit(1))
        if others is None:
            raise HTTPException(409, "LAST_ORGANIZATION_ADMIN")
    removed = []
    if role is None:
        removed = session.scalars(select(KnowledgeBaseMember).where(KnowledgeBaseMember.organization_id == org_id,
                                  KnowledgeBaseMember.user_id == target)).all()
        if any(item.role == "OWNER" and _other_owner(session, item.knowledge_base_id, target) is None for item in removed):
            raise HTTPException(409, "LAST_KNOWLEDGE_BASE_OWNER")
        dropped_libraries = {item.knowledge_base_id: item.role for item in removed}
        session.delete(member)
    elif member is None:
        session.add(OrganizationMember(organization_id=org_id, user_id=target, role=role))
    else:
        member.role = role
    before = {"role": old}
    if removed:
        before["knowledge_base_roles"] = dropped_libraries
    audit(session, org_id, actor, "SET_ORGANIZATION_MEMBER", "USER", target, before, {"role": role})


def set_library_member(session, actor, org_id, library_id, target, role, *, successor=None):
    org, _ = organization_for(session, actor, org_id, lock=True)
    _team_only(org)
    actor_role = require_library(session, org, actor, library_id, DISABLE)
    if session.get(OrganizationMember, (org_id, target)) is None:
        raise not_found()
    member = session.get(KnowledgeBaseMember, (library_id, target))
    old = member.role if member else None
    if actor_role == "MANAGER" and (successor is not None or any(value is not None and value not in MANAGED_ROLES
                                                                  for value in (old, role))):
        raise HTTPException(403, "ROLE_REQUIRED")
    if successor is not None:
        if old != "OWNER" or role == "OWNER" or successor == target:
            raise HTTPException(422, "INVALID_OWNER_TRANSFER")
        if session.get(OrganizationMember, (org_id, successor)) is None:
            raise not_found()
        replacement = session.get(KnowledgeBaseMember, (library_id, successor))
        before = replacement.role if replacement else None
        if replacement is None:
            session.add(KnowledgeBaseMember(organization_id=org_id, knowledge_base_id=library_id,
                                            user_id=successor, role="OWNER"))
        else:
            replacement.role = "OWNER"
        audit(session, org_id, actor, "TRANSFER_KNOWLEDGE_BASE_OWNER", "KNOWLEDGE_BASE", library_id,
              {"user_id": successor, "role": before}, {"user_id": successor, "role": "OWNER"})
    elif old == "OWNER" and role != "OWNER" and _other_owner(session, library_id, target) is None:
        raise HTTPException(409, "LAST_KNOWLEDGE_BASE_OWNER")
    if old == role:
        return
    if role is None:
        session.delete(member)
    elif member is None:
        session.add(KnowledgeBaseMember(organization_id=org_id, knowledge_base_id=library_id, user_id=target, role=role))
    else:
        member.role = role
    audit(session, org_id, actor, "SET_KNOWLEDGE_BASE_MEMBER", "KNOWLEDGE_BASE", library_id,
          {"user_id": target, "role": old}, {"user_id": target, "role": role})
