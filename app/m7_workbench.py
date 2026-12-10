"""Authorized read models for the knowledge management workbench."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.document_models import Document, DocumentIndexRun, DocumentVersion
from app.m1_access import (DISABLE, IndexScope, _roles, not_found, organization_for, require_document,
                           require_library, require_organization_admin, resolve_search_scope, scope_documents)
from app.m1_index import _existing_request
from app.m1_knowledge_models import KnowledgeAccessAudit, KnowledgeBase, KnowledgeBaseMember, Organization, OrganizationMember
from app.m1_retrieval import CANDIDATE_LIMIT, published_scope
from app.m1_workspace import _document_row, _versions
from app.m3_index_models import IndexDispatch, IndexRequest
from app.m4_parent_child import _read_artifact
from app.m7_retrieval_lab import compare_retrieval, evaluation_history
from app.models import User


class LabQuery(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", strict=True)

    question: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=CANDIDATE_LIMIT, ge=1, le=CANDIDATE_LIMIT)
    rerank: bool = False


class WorkbenchResponse(JSONResponse):
    def __init__(self, content, **kwargs):
        super().__init__(content, **kwargs)
        self.headers["Cache-Control"] = "no-store"


def _document_version(session, user_id, org_id, version_id):
    org, _ = organization_for(session, user_id, org_id)
    version = session.get(DocumentVersion, version_id)
    if version is None:
        raise not_found()
    return require_document(session, org, user_id, version.document_id), version


def _preview(engine, root, org_id, user_id, version_id):
    with Session(engine) as session:
        binding, version = _document_version(session, user_id, org_id, version_id)
        run = _existing_request(session, binding, version_id)
        if run is None:
            raise HTTPException(404, "PARSE_ARTIFACT_NOT_READY")
        source, digest, document_id, original = run.source_path, run.source_sha256, version.document_id, version.sha256
    try:
        artifact = _read_artifact(root, source, digest)
        if (artifact.document_id, artifact.document_version_id, artifact.canonical.document_ref.content_hash) != (
                document_id, version_id, f"sha256:{original}"):
            raise ValueError("artifact version mismatch")
        artifact.batch.validate_against(artifact.canonical)
    except (ValueError, OSError):
        raise HTTPException(409, "PARSE_ARTIFACT_UNAVAILABLE") from None
    return artifact


def _block_on_page(block, page):
    return any(span.kind == "pdf" and span.page_number == page for span in block.source_locator.spans)


def _child_row(artifact, children):
    parents = {parent.parent_id: parent for parent in artifact.batch.parents}
    links = {link.chunk_id: link.parent_id for link in artifact.batch.links}
    return [{"id": child.chunk_id, "type": child.chunk_type, "text": child.display_text,
             "tokens": child.token_count, "source_locator": child.source_locator.model_dump(mode="json"),
             "block_ids": child.source_block_ids, "parent_id": (parent := parents[links[child.chunk_id]]).parent_id,
             "parent_scope": parent.scope, "parent_child_ids": parent.child_chunk_ids,
             "parent_text": parent.context_text[:4000], "parent_text_truncated": len(parent.context_text) > 4000}
            for child in children]


def build_workbench_router(engine, client, root, profile, embed, authenticate):
    router = APIRouter(prefix="/m1/workbench", default_response_class=WorkbenchResponse)
    org_path = "/organizations/{org_id}"

    @router.get("/organizations")
    def organizations(user_id=Depends(authenticate)):
        with Session(engine) as session:
            rows = session.execute(select(Organization, OrganizationMember.role).select_from(Organization)
                .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
                .where(OrganizationMember.user_id == user_id,
                       Organization.personal_owner_id.is_(None) | (Organization.personal_owner_id == user_id))
                .order_by(Organization.personal_owner_id.is_(None), Organization.id)).all()
            return [{"id": row.id, "name": row.name, "role": role, "personal": row.personal_owner_id is not None}
                    for row, role in rows]

    @router.get(org_path + "/libraries")
    def libraries(org_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            org, _ = organization_for(session, user_id, org_id)
            roles = _roles(session, org, user_id)
            rows = session.scalars(select(KnowledgeBase).where(KnowledgeBase.id.in_(roles)).order_by(KnowledgeBase.id))
            return [{"id": row.id, "name": row.name, "role": roles[row.id]} for row in rows]

    @router.get(org_path + "/members")
    def organization_members(org_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
            rows = session.execute(select(User.id, User.username, OrganizationMember.role).select_from(User)
                .join(OrganizationMember, OrganizationMember.user_id == User.id)
                .where(OrganizationMember.organization_id == org_id).order_by(User.id)).all()
            return [{"id": row.id, "username": row.username, "role": row.role} for row in rows]

    @router.get(org_path + "/libraries/{library_id}/members")
    def library_members(org_id: int, library_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            org, _ = organization_for(session, user_id, org_id)
            require_library(session, org, user_id, library_id, DISABLE)
            rows = session.execute(select(User.id, User.username, KnowledgeBaseMember.role).select_from(User)
                .join(KnowledgeBaseMember, KnowledgeBaseMember.user_id == User.id)
                .where(KnowledgeBaseMember.organization_id == org_id, KnowledgeBaseMember.knowledge_base_id == library_id)
                .order_by(User.id)).all()
            return [{"id": row.id, "username": row.username, "role": row.role} for row in rows]

    @router.get(org_path + "/audit")
    def access_audit(org_id: int, before: int | None = Query(None, gt=0), user_id=Depends(authenticate)):
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
            query = select(KnowledgeAccessAudit).where(KnowledgeAccessAudit.organization_id == org_id)
            if before is not None:
                query = query.where(KnowledgeAccessAudit.id < before)
            rows = session.scalars(query.order_by(KnowledgeAccessAudit.id.desc()).limit(51)).all()
            keys = ("id", "created_at", "actor_user_id", "action", "subject_type", "subject_id")
            return {"items": [{key: getattr(row, key) for key in keys} for row in rows[:50]],
                    "next": rows[49].id if len(rows) > 50 else None}

    @router.get(org_path + "/libraries/{library_id}/documents")
    def documents(org_id: int, library_id: int, q: str = Query("", max_length=100),
                  before: int | None = Query(None, gt=0), user_id=Depends(authenticate)):
        with Session(engine) as session:
            scope = resolve_search_scope(session, user_id, org_id, knowledge_base_ids=(library_id,))
            bindings = {row.document_id: row for row in scope_documents(session, scope, include_disabled=True)}
            statement = select(Document).where(Document.id.in_(bindings), Document.title.contains(q.strip(), autoescape=True))
            if before is not None:
                statement = statement.where(Document.id < before)
            rows = session.scalars(statement.order_by(Document.id.desc()).limit(26)).all()
            generations = published_scope(session, profile, scope)
            items = []
            for document in rows[:25]:
                version = session.scalar(_versions(document.id).limit(1))
                binding = bindings[document.id]
                item = (_document_row(session, document, version, binding, generations, profile) if version else
                        {"id": document.id, "title": document.title, "latest_version": None, "can_search": False})
                items.append({**item, "disabled": bool(binding.disabled)})
            return {"items": items, "next": rows[24].id if len(rows) > 25 else None}

    @router.get(org_path + "/documents/{document_id}/versions")
    def versions(org_id: int, document_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            org, _ = organization_for(session, user_id, org_id)
            require_document(session, org, user_id, document_id)
            rows = session.scalars(_versions(document_id))
            return [{"id": version.id, "number": version.version_number, "filename": version.original_filename,
                     "created_at": version.created_at} for version in rows]

    @router.get(org_path + "/versions/{version_id}/runs")
    def index_runs(org_id: int, version_id: int, before: int | None = Query(None, gt=0), user_id=Depends(authenticate)):
        with Session(engine) as session:
            binding, version = _document_version(session, user_id, org_id, version_id)
            scope = resolve_search_scope(session, user_id, org_id, document_id=version.document_id)
            generations = published_scope(session, profile, scope)
            statement = (select(DocumentIndexRun, IndexRequest.id, IndexDispatch)
                         .join(IndexDispatch, IndexDispatch.run_id == DocumentIndexRun.id)
                         .join(IndexRequest, IndexRequest.id == IndexDispatch.request_id)
                         .join(IndexScope, IndexScope.request_id == IndexRequest.id)
                         .where(DocumentIndexRun.document_version_id == version_id, IndexRequest.version_id == version_id,
                                IndexScope.organization_id == org_id, IndexScope.knowledge_base_id == binding.knowledge_base_id,
                                IndexScope.document_id == version.document_id,
                                DocumentIndexRun.collection_name == profile.collection_name))
            if before is not None:
                statement = statement.where(DocumentIndexRun.id < before)
            rows = session.execute(statement.order_by(DocumentIndexRun.id.desc()).limit(26)).all()
            items = []
            for run, request_id, dispatch in rows[:25]:
                duration = (run.finished_at - run.started_at).total_seconds() if run.finished_at and run.started_at else None
                items.append({"id": run.id, "request_id": request_id, "attempt": dispatch.attempt, "status": run.status,
                              "dispatch": dispatch.state, "reason": dispatch.last_error, "created_at": run.created_at,
                              "started_at": run.started_at, "finished_at": run.finished_at, "duration_seconds": duration,
                              "indexed": run.indexed_count, "total": run.chunk_count, "published": (version_id, run.id) in generations})
            return {"items": items, "next": rows[24][0].id if len(rows) > 25 else None}

    @router.get(org_path + "/versions/{version_id}/preview")
    def preview(org_id: int, version_id: int, view: Literal["blocks", "chunks"] = "blocks",
                offset: int = Query(0, ge=0), page: int | None = Query(None, gt=0), user_id=Depends(authenticate)):
        artifact = _preview(engine, root, org_id, user_id, version_id)
        size = 12
        if view == "blocks":
            records = [block for block in artifact.canonical.blocks if page is None or _block_on_page(block, page)]
            items = [block.model_dump(mode="json", exclude_none=True) for block in records[offset:offset + size]]
        else:
            records = artifact.batch.children
            items = _child_row(artifact, records[offset:offset + size])
        with Session(engine) as session:
            _document_version(session, user_id, org_id, version_id)
        return {"items": items, "count": len(records), "next": offset + size if offset + size < len(records) else None,
                "pages": [item.page_number for item in artifact.canonical.pages]}

    @router.post(org_path + "/libraries/{library_id}/search-lab")
    def search_lab(org_id: int, library_id: int, query: LabQuery, user_id=Depends(authenticate)):
        return compare_retrieval(engine, client, profile, embed, user_id, org_id, library_id,
                                 query.question, query.limit, use_rerank=query.rerank)

    @router.get(org_path + "/evaluations")
    def evaluations(org_id: int, user_id=Depends(authenticate)):
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
        return evaluation_history()

    return router
