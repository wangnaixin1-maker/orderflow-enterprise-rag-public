"""Isolated HTTP entry points for M1 knowledge authorization."""

import logging
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.document_models import Document, DocumentProcessingRun, DocumentVersion
from app.document_paths import stored_path
from app.m1_access import (create_library, create_organization, not_found, organization_for, require_document,
                          resolve_search_scope, scope_documents, set_library_member, set_organization_member)
from app.m1_answer import ScopedQA
from app.m1_case_promotion import build_case_promotion_router
from app.m1_case_promotion_models import CandidateCase, CandidateEvent, CandidateRevision, DatasetAsset, DatasetVersion
from app.m1_feedback import build_feedback_router
from app.m1_feedback_loop import build_feedback_loop_router
from app.m1_feedback_models import FeedbackReport, FeedbackReviewContext, FeedbackReviewEvent, FeedbackTraceLink
from app.m1_feedback_review import build_feedback_review_router
from app.m1_index import disable_document, rename_document, request_index, save_version
from app.m1_observability import AnswerTelemetryMiddleware, answer_completed, answer_failed
from app.m1_workspace import build_workspace_router
from app.m4_parent_child import _profile_supported
from app.m5_qa import Question, _sse
from app.m7_workbench import build_workbench_router
from app.models import User
from app.parser_adapter import MAX_SOURCE_BYTES


LOGGER = logging.getLogger(__name__)
Identity = Annotated[int, Field(gt=0, strict=True)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Name(Input):
    name: str = Field(min_length=1, max_length=100)


class OrganizationRole(Input):
    role: Literal["ADMIN", "MEMBER"] | None


class LibraryRole(Input):
    role: Literal["OWNER", "MANAGER", "EDITOR", "VIEWER"] | None
    successor_user_id: Identity | None = None


class Conversation(Input):
    organization_id: Identity | None = None


class ScopedQuestion(Question):
    knowledge_base_ids: list[Identity] | None = Field(default=None, max_length=100)


def _file(root, relative, *, name=None, media=None):
    try:
        path = stored_path(root, relative)
    except ValueError:
        raise not_found() from None
    if not path.is_file():
        raise not_found()
    return FileResponse(path, filename=name, media_type=media, headers={"Cache-Control": "no-store"})


def build_m1_app(engine, client, root, profile, *, auth_secret, embed, generate=None, stock=None,
                 feedback_enabled=False, feedback_review_enabled=False, case_promotion_enabled=False,
                 feedback_loop_storage=None):
    if engine.dialect.name not in {"mysql", "mariadb"} or not _profile_supported(profile) or not profile.collection_name.startswith("m1_"):
        raise ValueError("M1 requires a MySQL database and a dedicated M1 publication profile")
    engine = engine.execution_options(isolation_level="READ COMMITTED")
    if feedback_review_enabled and not feedback_enabled:
        raise ValueError("M1 feedback review requires the collector")
    if case_promotion_enabled and not feedback_review_enabled:
        raise ValueError("M1 case promotion requires feedback review")
    if feedback_loop_storage is not None and not case_promotion_enabled:
        raise ValueError("M1 feedback loop requires case promotion")
    if feedback_enabled:
        schema = inspect(engine)
        if not all(schema.has_table(model.__tablename__) for model in (FeedbackTraceLink, FeedbackReport)):
            raise ValueError("M1 feedback requires the CE-04-01 migration")
        if feedback_review_enabled and not all(schema.has_table(model.__tablename__)
                                               for model in (FeedbackReviewContext, FeedbackReviewEvent)):
            raise ValueError("M1 feedback review requires the CE-04-02 migration")
        if case_promotion_enabled and not all(schema.has_table(model.__tablename__) for model in (
                CandidateCase, CandidateRevision, CandidateEvent, DatasetVersion, DatasetAsset)):
            raise ValueError("M1 case promotion requires the CE-04-03 migration")
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    options = {key: value for key, value in (("generate", generate), ("stock", stock)) if value is not None}
    qa = ScopedQA(engine, client, root, profile, embed, feedback_enabled=feedback_enabled,
                  feedback_review_enabled=feedback_review_enabled, **options)
    app = FastAPI()
    if feedback_enabled or os.getenv("ORDERFLOW_M1_OBSERVABILITY_ENABLED", "0") == "1":
        app.add_middleware(AnswerTelemetryMiddleware)
    bearer = HTTPBearer(auto_error=False)

    def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        unauthorized = HTTPException(401, "UNAUTHORIZED", headers={"WWW-Authenticate": "Bearer"})
        if credentials is None:
            raise unauthorized
        try:
            token = jwt.decode(credentials.credentials, auth_secret, algorithms=["HS256"], options={"require": ["sub", "exp"]})
            user_id = int(token["sub"])
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise unauthorized from None
        with Session(engine) as session:
            if user_id < 1 or session.get(User, user_id) is None:
                raise unauthorized
        return user_id

    @app.post("/m1/organizations", status_code=201)
    def organization(data: Name, user_id: int = Depends(authenticate)):
        with Session(engine) as session, session.begin():
            return {"id": create_organization(session, user_id, data.name)}

    @app.put("/m1/organizations/{org}/members/{target}", status_code=204)
    def organization_member(org: int, target: int, data: OrganizationRole, user_id: int = Depends(authenticate)):
        with Session(engine) as session, session.begin():
            set_organization_member(session, user_id, org, target, data.role)

    @app.post("/m1/organizations/{org}/knowledge-bases", status_code=201)
    def library(org: int, data: Name, user_id: int = Depends(authenticate)):
        with Session(engine) as session, session.begin():
            return {"id": create_library(session, user_id, org, data.name)}

    @app.put("/m1/organizations/{org}/knowledge-bases/{library_id}/members/{target}", status_code=204)
    def library_member(org: int, library_id: int, target: int, data: LibraryRole, user_id: int = Depends(authenticate)):
        with Session(engine) as session, session.begin():
            set_library_member(session, user_id, org, library_id, target, data.role, successor=data.successor_user_id)

    @app.post("/m1/organizations/{org}/knowledge-bases/{library_id}/documents", status_code=201)
    def upload(org: int, library_id: int, file: UploadFile, title: Annotated[str, Form(min_length=1, max_length=100)],
               user_id: int = Depends(authenticate)):
        if not title.strip():
            raise HTTPException(422, "INVALID_DOCUMENT_TITLE")
        return save_version(engine, root, user_id, org, file.filename, file.file.read(MAX_SOURCE_BYTES + 1),
                            library_id=library_id, title=title)

    @app.post("/m1/organizations/{org}/documents/{document_id}/versions", status_code=201)
    def version(org: int, document_id: int, file: UploadFile, user_id: int = Depends(authenticate)):
        return save_version(engine, root, user_id, org, file.filename, file.file.read(MAX_SOURCE_BYTES + 1), document_id=document_id)

    @app.post("/m1/organizations/{org}/documents/{document_id}/disable", status_code=204)
    def disable(org: int, document_id: int, user_id: int = Depends(authenticate)):
        disable_document(engine, user_id, org, document_id)

    @app.patch("/m1/organizations/{org}/documents/{document_id}", status_code=204)
    def rename(org: int, document_id: int, title: Name, user_id: int = Depends(authenticate)):
        rename_document(engine, user_id, org, document_id, title.name)

    @app.post("/m1/organizations/{org}/versions/{version_id}/index", status_code=202)
    def index(org: int, version_id: int, rebuild_key: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{1,96}$")] = None,
              user_id: int = Depends(authenticate)):
        return request_index(engine, root, profile, user_id, org, version_id, rebuild_key=rebuild_key)

    @app.get("/m1/organizations/{org}/documents")
    def documents(org: int, library_id: int | None = None, include_disabled: bool = False, user_id: int = Depends(authenticate)):
        with Session(engine) as session:
            scope = resolve_search_scope(session, user_id, org, knowledge_base_ids=None if library_id is None else (library_id,))
            bindings = {row.document_id: row for row in scope_documents(session, scope, include_disabled=include_disabled)}
            rows = session.execute(select(Document.id, Document.title).where(Document.id.in_(bindings))
                                   .order_by(Document.id)).all()
            return [{"id": document_id, "title": title, "knowledge_base_id": bindings[document_id].knowledge_base_id,
                     "disabled": bool(bindings[document_id].disabled)}
                    for document_id, title in rows]

    @app.get("/m1/organizations/{org}/versions/{version_id}/file")
    def download(org: int, version_id: int, user_id: int = Depends(authenticate)):
        with Session(engine) as session:
            organization_row, _ = organization_for(session, user_id, org)
            record = session.get(DocumentVersion, version_id)
            if record is None:
                raise not_found()
            require_document(session, organization_row, user_id, record.document_id)
            return _file(root, record.storage_path, name=record.original_filename)

    @app.get("/m1/organizations/{org}/processing-runs/{run_id}")
    @app.get("/m1/organizations/{org}/processing-runs/{run_id}/result")
    def parse_status(org: int, run_id: int, request: Request, user_id: int = Depends(authenticate)):
        with Session(engine) as session:
            organization_row, _ = organization_for(session, user_id, org)
            run = session.get(DocumentProcessingRun, run_id)
            if run is None:
                raise not_found()
            record = session.get(DocumentVersion, run.document_version_id)
            if record is None:
                raise not_found()
            require_document(session, organization_row, user_id, record.document_id)
            if request.url.path.endswith("/result"):
                if run.status != "SUCCESS" or not run.result_path:
                    raise not_found()
                return _file(root, run.result_path, media="application/json")
            return {"id": run.id, "version_id": run.document_version_id, "status": run.status}

    @app.post("/m1/conversations", status_code=201)
    def create_conversation(data: Conversation, user_id: int = Depends(authenticate)):
        return qa.create(user_id, data.organization_id)

    def run_answer(user_id, conversation_id, question):
        try:
            result = qa.answer(user_id, conversation_id, question)
        except HTTPException as error:
            answer_failed(error.detail)
            raise
        except Exception as error:
            answer_failed(None)
            LOGGER.warning("M1 QA dependency error type=%s", type(error).__name__)
            raise HTTPException(503, "DEPENDENCY_ERROR") from None
        answer_completed(result.get("answer_status"))
        return result

    @app.post("/m1/conversations/{conversation_id}/answer")
    def answer(conversation_id: int, question: ScopedQuestion, user_id: int = Depends(authenticate)):
        return run_answer(user_id, conversation_id, question)

    @app.post("/m1/conversations/{conversation_id}/stream")
    def stream(conversation_id: int, question: ScopedQuestion, user_id: int = Depends(authenticate)):
        qa.check_conversation(user_id, conversation_id)

        def events():
            yield _sse("status", {"status": "VERIFYING"})
            try:
                result = run_answer(user_id, conversation_id, question)
            except HTTPException as error:
                yield _sse("error", {"code": error.detail})
                return
            yield _sse("text", {"text": result["answer"]})
            yield _sse("done", result)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/m1/conversations/{conversation_id}/messages")
    def history(conversation_id: int, user_id: int = Depends(authenticate)):
        return qa.history(user_id, conversation_id)

    app.include_router(build_workspace_router(engine, root, profile, authenticate))
    app.include_router(build_workbench_router(engine, client, root, profile, embed, authenticate))
    if feedback_enabled:
        app.include_router(build_feedback_router(engine, authenticate))
    if feedback_review_enabled:
        app.include_router(build_feedback_review_router(engine, root, profile, authenticate))
    if case_promotion_enabled:
        app.include_router(build_case_promotion_router(engine, root, profile, authenticate))
    if feedback_loop_storage is not None:
        app.include_router(build_feedback_loop_router(engine, feedback_loop_storage, authenticate))
    return app
