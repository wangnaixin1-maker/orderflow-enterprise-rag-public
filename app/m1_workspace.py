"""Read models for the existing workspace backed by M1 authorization and publication."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.ai_models import AIConversation
from app.document_models import Document, DocumentIndexRun, DocumentVersion
from app.m1_access import (ConversationScope, IndexScope, document_binding, not_found, organization_for,
                           require_document, resolve_search_scope, scope_documents)
from app.m1_answer import _conversation
from app.m1_knowledge_migration import _complete_private_space, _private_space
from app.m1_knowledge_models import Organization, OrganizationMember
from app.m1_retrieval import published_scope
from app.m3_index_models import IndexDispatch, IndexManifest
from app.m5_evidence_package import _load_source, _units
from app.models import User
from app.retrieval_repository import build_index_point_id


def _versions(doc_id):
    return select(DocumentVersion).where(DocumentVersion.document_id == doc_id).order_by(
        DocumentVersion.version_number.desc(), DocumentVersion.id.desc())


def _document_row(session, document, version, binding, generations, profile):
    latest_run = session.execute(select(DocumentIndexRun, IndexDispatch.state).join(IndexDispatch)
        .join(IndexScope, IndexScope.request_id == IndexDispatch.request_id)
        .where(DocumentIndexRun.document_version_id == version.id,
               DocumentIndexRun.collection_name == profile.collection_name,
               IndexScope.organization_id == binding.organization_id,
               IndexScope.knowledge_base_id == binding.knowledge_base_id,
               IndexScope.document_id == document.id)
        .order_by(DocumentIndexRun.id.desc()).limit(1)).first()
    published = next((run for ver, run in generations if ver == version.id), None)
    recent, lifecycle = latest_run if latest_run else (None, None)
    return {
        "id": document.id, "title": document.title, "purpose": "KNOWLEDGE", "created_at": document.created_at,
        "organization_id": binding.organization_id, "can_view": True, "can_search": published is not None,
        "search_reason": "READY" if published else "INDEX_NOT_READY",
        "parse_status": "SUCCESS" if recent else "NOT_STARTED", "index_run_id": published,
        "index_status": recent.status if recent else None, "index_lifecycle": lifecycle,
        "processing_run_id": recent.source_processing_run_id if recent else None,
        "latest_version": {"version_id": version.id, "version_number": version.version_number,
                           "original_filename": version.original_filename, "file_size": version.file_size,
                           "parse_status": "SUCCESS" if recent else "PENDING", "latest_processing_run_id": None,
                           "latest_index_run": None},
    }


def _citation_preview(engine, root, session, generations, version, run, chunk, row):
    generation = generations.get((version, run))
    if generation is None or build_index_point_id(run, chunk) not in generation.points:
        raise not_found()
    manifest = session.get(IndexManifest, run)
    if manifest is None or manifest.verified_at is None:
        raise not_found()
    hit = {"user_id": generation.uploader_id, "document_id": generation.document_id,
           "document_version_id": version, "index_run_id": run,
           "parent_artifact_sha256": manifest.manifest["source_sha256"]}
    try:
        children, _, blocks, _, _ = _load_source(engine, root, hit)
        units = [(text, location.model_dump(mode="json"))
                 for _, text, location, _, table_row in _units(children[chunk], blocks, {})
                 if row is None or (table_row and table_row.row_index == row)]
    except (KeyError, TypeError, ValueError, OSError):
        raise not_found() from None
    if not units:
        raise not_found()
    return {"chunk_id": chunk, "text": "\n".join(text for text, _ in units),
            "locations": [location for _, location in units]}


def _conversation_row(row, organization_id):
    return {"id": row.id, "title": row.title, "created_at": row.created_at,
            "user_id": row.user_id, "organization_id": organization_id}


def build_workspace_router(engine, root, profile, authenticate):
    router = APIRouter(prefix="/m1")

    @router.post("/workspace/private-space")
    def private_space(user_id=Depends(authenticate)):
        with Session(engine) as session, session.begin():
            session.get(User, user_id, with_for_update=True)
            space = _private_space(session, user_id, lock=True)
            if space.conflict:
                raise HTTPException(409, "PRIVATE_SPACE_CONFLICT")
            org_id, base_id = _complete_private_space(session, user_id, space)
            return {"organization_id": org_id, "knowledge_base_id": base_id}

    @router.get("/workspace/documents")
    def documents(organization_id: int | None = Query(None, gt=0), q: str = Query("", max_length=100),
                  last_id: int | None = Query(None, gt=0), page_size: int = Query(20, ge=1, le=100),
                  user_id=Depends(authenticate)):
        with Session(engine) as session:
            if organization_id is None and not session.scalar(select(Organization.id).where(Organization.personal_owner_id == user_id)):
                return {"items": [], "total": 0, "next_last_id": None}
            scope = resolve_search_scope(session, user_id, organization_id)
            bindings = {row.document_id: row for row in scope_documents(session, scope)}
            statement = select(Document).where(Document.id.in_(bindings), Document.title.contains(q.strip(), autoescape=True))
            total = session.scalar(select(func.count()).select_from(statement.subquery()))
            if last_id is not None:
                statement = statement.where(Document.id < last_id)
            rows = session.scalars(statement.order_by(Document.id.desc()).limit(page_size + 1)).all()
            generations = published_scope(session, profile, scope)
            items = []
            for document in rows[:page_size]:
                version = session.scalar(_versions(document.id).limit(1))
                if version:
                    items.append(_document_row(session, document, version, bindings[document.id], generations, profile))
            return {"items": items, "total": total, "next_last_id": rows[page_size - 1].id if len(rows) > page_size else None}

    @router.get("/workspace/documents/{document_id}")
    def document(document_id: int, version_id: int | None = Query(None, gt=0),
                 index_run_id: int | None = Query(None, gt=0), chunk_id: str | None = Query(None, max_length=200),
                 row_index: int | None = Query(None, ge=0), user_id=Depends(authenticate)):
        if any(value is not None for value in (index_run_id, chunk_id, row_index)) and not (version_id and index_run_id and chunk_id):
            raise HTTPException(422, "INVALID_SOURCE_LOCATOR")
        with Session(engine) as session:
            binding = document_binding(session, document_id)
            if binding is None:
                raise not_found()
            org, _ = organization_for(session, user_id, binding.organization_id)
            binding = require_document(session, org, user_id, document_id)
            versions = session.scalars(_versions(document_id)).all()
            version = next((v for v in versions if v.id == version_id), versions[0] if versions and version_id is None else None)
            if version is None:
                raise not_found()
            scope = resolve_search_scope(session, user_id, org.id, document_id=document_id)
            generations = published_scope(session, profile, scope)
            result = _document_row(session, session.get(Document, document_id), version, binding, generations, profile)
            result.update(versions=[{"id": v.id, "version_number": v.version_number} for v in versions],
                          historical=version.id != versions[0].id, source_chunk=None)
            if index_run_id is not None:
                result["source_chunk"] = _citation_preview(engine, root, session, generations,
                                                           version.id, index_run_id, chunk_id, row_index)
                if (version.id, index_run_id) not in published_scope(session, profile, scope):
                    raise not_found()
            return result

    @router.get("/conversations")
    def conversations(user_id=Depends(authenticate)):
        with Session(engine) as session:
            private = session.scalar(select(Organization.id).where(Organization.personal_owner_id == user_id))
            organization_id = func.coalesce(ConversationScope.organization_id, private)
            rows = session.execute(select(AIConversation, Organization.id).select_from(AIConversation)
                .outerjoin(ConversationScope, ConversationScope.conversation_id == AIConversation.id)
                .join(Organization, Organization.id == organization_id)
                .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
                .where(AIConversation.user_id == user_id, OrganizationMember.user_id == user_id,
                       or_(Organization.personal_owner_id.is_(None), Organization.personal_owner_id == user_id))
                .order_by(AIConversation.id.desc()).limit(100)).all()
            return {"items": [_conversation_row(row, org_id) for row, org_id in rows]}

    @router.get("/conversations/{conversation_id}")
    def conversation(conversation_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            org = _conversation(session, user_id, conversation_id)
            return _conversation_row(session.get(AIConversation, conversation_id), org.id)

    return router
