"""Opt-in business API and index worker for the M1 staging environment."""

import argparse
from contextlib import asynccontextmanager, closing, contextmanager
from hashlib import sha1
import json
import os
from pathlib import Path
import re
from time import sleep
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from qdrant_client import QdrantClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette._utils import get_route_path
from starlette.responses import JSONResponse

from app.cors import configure_cors
from app.document_models import DocumentVersion
from app.embedding_client import embed_texts
from app.m1_access import IndexScope
from app.m1_api import build_m1_app
from app.m1_feedback_loop import FeedbackLoopStorage
from app.m1_index import _index_binding, process_pending_indexes, request_index
from app.m1_knowledge_migration import backfill_private_knowledge, preview_private_backfill
from app.m1_knowledge_models import KnowledgeBase, knowledge_documents
from app.m1_observability import m1_stage
from app.m1_rollback import LEGACY_KNOWLEDGE_PATHS, M1RollbackGateway
from app.m3_index_lifecycle import Candidate, PipelineProfile, _now, recover_expired
from app.m3_index_models import IndexDispatch, IndexRequest
from app.m4_parent_child import CHUNKER, PROTOCOL
from app.m5_claim_answer import ClaimDraft, DraftClaim, EXCERPT_SENTENCE, _requested_fields, request_claims
from app.rag_config import EMBEDDING_DIGEST, EMBEDDING_DIMENSION, EMBEDDING_MODEL, INDEX_CHUNK_SIZE, INDEX_OVERLAP


class StagingMode:
    def __init__(self, path: Path):
        self.path = path

    def active(self):
        try:
            return self.path.read_text(encoding="ascii").strip() == "active"
        except (OSError, UnicodeError):
            return False

    def write(self, mode):
        if mode not in {"active", "rollback"}:
            raise ValueError("invalid M1 staging mode")
        pending = self.path.with_name(f".{self.path.name}.{uuid4().hex}")
        try:
            pending.write_text(mode + "\n", encoding="ascii")
            pending.replace(self.path)
        finally:
            pending.unlink(missing_ok=True)


def _under(path, prefix):
    return path == prefix or path.startswith(prefix + "/")


class StagingGateway:
    def __init__(self, legacy, scoped, mode):
        self.legacy = legacy
        self.scoped = scoped
        self.mode = mode
        self.rollback = M1RollbackGateway(legacy, scoped)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.legacy(scope, receive, send)
            return
        path = get_route_path(scope)
        active = self.mode.active()
        # Workspace documents includes old metadata and legacy source links.
        blocked = _under(path, "/workspace/documents") or (
            active and any(_under(path, prefix) for prefix in LEGACY_KNOWLEDGE_PATHS)
        )
        if blocked:
            status, detail = (410, "USE_M1_KNOWLEDGE_API") if active else (503, "KNOWLEDGE_ROLLBACK_ACTIVE")
            response = JSONResponse({"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        if not active:
            await self.rollback(scope, receive, send)
            return
        app = self.scoped if _under(path, "/m1") else self.legacy
        await app(scope, receive, send)


def _runtime():
    from app.database import engine

    # Require explicit endpoints and paths before constructing a staging runtime.
    collection = os.environ["ORDERFLOW_M1_COLLECTION"]
    if not re.fullmatch(r"m1_[a-z0-9_]{1,100}", collection):
        raise ValueError("M1 staging requires a dedicated collection")
    if engine.url.database != os.environ["ORDERFLOW_DB_NAME"]:
        raise ValueError("M1 staging database does not match explicit configuration")
    root = Path(os.environ["ORDERFLOW_DOCUMENT_ROOT"]).resolve()
    mode = StagingMode(Path(os.environ["ORDERFLOW_M1_MODE_PATH"]).resolve())
    endpoint = os.environ["ORDERFLOW_QDRANT_URL"]
    profile = PipelineProfile(parser_version=PROTOCOL, chunker_version=CHUNKER, collection_name=collection,
                              model_name=EMBEDDING_MODEL, model_digest=EMBEDDING_DIGEST, dimension=EMBEDDING_DIMENSION,
                              chunk_size=INDEX_CHUNK_SIZE, overlap=INDEX_OVERLAP)
    return engine.execution_options(isolation_level="READ COMMITTED"), root, mode, endpoint, profile


def _embed(profile, texts):
    return embed_texts(texts, profile.model_name, profile.model_digest, profile.dimension)


def _staging_claims(payload, *, timeout_seconds):
    with m1_stage("draft"):
        fields, topic = _requested_fields(payload["question"])
        if fields == ("excerpt",):
            matches = {}
            for item in payload["evidence"]:
                for match in EXCERPT_SENTENCE.finditer(item["text"]):
                    if topic in match[0]:
                        matches.setdefault(match[0].strip(), []).append(item["source_id"])
            if len(matches) == 1:
                (quote, ids), = matches.items()
                try:
                    # The existing claim validator still verifies each proposed source span.
                    claims = tuple(DraftClaim(field="excerpt", value=quote, evidence_id=source_id)
                                   for source_id in dict.fromkeys(ids))
                    return ClaimDraft(claims=claims).model_dump_json()
                except ValidationError:
                    pass
    with m1_stage("model"):
        return request_claims(payload, timeout_seconds=timeout_seconds)


def create_app():
    engine, root, mode, endpoint, profile = _runtime()
    from app.main import JWT_SECRET_KEY, app as legacy

    client = QdrantClient(url=endpoint, timeout=10)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            async with legacy.router.lifespan_context(legacy):
                yield
        finally:
            client.close()
            engine.dispose()

    feedback_loop = None
    if os.getenv("ORDERFLOW_M1_FEEDBACK_LOOP_ENABLED") == "1":
        feedback_loop = FeedbackLoopStorage(Path(os.environ["ORDERFLOW_M1_FEEDBACK_REPORT_ROOT"]),
                                            Path(os.environ["ORDERFLOW_CE04_REPLAY_ROOT"]),
                                            os.getenv("ORDERFLOW_M1_BUSINESS_FEEDBACK_CLASS", "UNKNOWN"))
    scoped = build_m1_app(engine, client, root, profile, auth_secret=JWT_SECRET_KEY,
                          embed=lambda query: _embed(profile, [query])[0], generate=_staging_claims,
                          feedback_enabled=os.getenv("ORDERFLOW_M1_FEEDBACK_ENABLED") == "1",
                          feedback_review_enabled=os.getenv("ORDERFLOW_M1_FEEDBACK_REVIEW_ENABLED") == "1",
                          case_promotion_enabled=os.getenv("ORDERFLOW_M1_CASE_PROMOTION_ENABLED") == "1",
                          feedback_loop_storage=feedback_loop)
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    configure_cors(app, methods=("GET", "HEAD", "POST", "PUT", "PATCH"))
    app.mount("/", StagingGateway(legacy, scoped, mode))
    return app


@contextmanager
def _worker_lock(engine, timeout):
    # Connection-scoped across worker processes. A disconnect releases it.
    with engine.connect() as conn:
        database = conn.exec_driver_sql("SELECT DATABASE()").scalar_one()
        if not database:
            raise RuntimeError("M1 Worker requires a selected database")
        # Keep the original lock key without relying on SHA1 availability in MySQL.
        name = "orderflow:m1:" + sha1(database.encode("utf-8"), usedforsecurity=False).hexdigest()
        locked = conn.scalar(text("SELECT GET_LOCK(:name, :timeout)"), {"name": name, "timeout": timeout}) == 1
        try:
            yield locked
        finally:
            if locked:
                conn.scalar(text("SELECT RELEASE_LOCK(:name)"), {"name": name})


def run_worker_once(engine, root, mode, client):
    with _worker_lock(engine, timeout=0) as locked:
        if not locked:
            return {"status": "BUSY", "results": {}}
        if not mode.active():
            return {"status": "PAUSED", "results": {}}
        with Session(engine) as session:
            expired = session.execute(
                select(IndexRequest.id, IndexRequest.version_id, IndexDispatch.run_id)
                .join(IndexScope, IndexRequest.id == IndexScope.request_id)
                .join(IndexDispatch, IndexRequest.current_run_id == IndexDispatch.run_id)
                .where(IndexDispatch.state == "CLAIMED", IndexDispatch.lease_until <= _now(session))
                .order_by(IndexDispatch.lease_until, IndexDispatch.run_id).limit(20)
            ).all()
        for row in expired:
            candidate = Candidate(*row)
            with Session(engine) as session, session.begin():
                if _index_binding(session, candidate) is not None:
                    recover_expired(session, candidate)
        return {"status": "ACTIVE", "results": process_pending_indexes(engine, root, client, _embed)}


def migration_preview(engine):
    with engine.connect() as conn:
        conn.exec_driver_sql("START TRANSACTION READ ONLY")
        with Session(bind=conn) as session:
            return preview_private_backfill(session)


def rebuild_private_index(engine, root, profile):
    docs = knowledge_documents
    latest = (select(DocumentVersion.id).where(DocumentVersion.document_id == docs.c.id)
              .order_by(DocumentVersion.version_number.desc()).limit(1).correlate(docs).scalar_subquery())
    with Session(engine) as session:
        candidates = session.execute(
            select(docs.c.id, KnowledgeBase.organization_id, docs.c.user_id, latest)
            .select_from(docs.join(KnowledgeBase, KnowledgeBase.id == docs.c.knowledge_base_id))
            .where(docs.c.purpose == "KNOWLEDGE", KnowledgeBase.personal_owner_id == docs.c.user_id)
            .order_by(docs.c.id)
        ).all()
    results = {}
    for document, organization, owner, version_id in candidates:
        if version_id is None:
            results[document] = {"status": "BLOCKED", "error": "VERSION_MISSING"}
            continue
        try:
            results[document] = {"status": "QUEUED", **request_index(engine, root, profile, owner, organization, version_id)}
        except HTTPException as error:
            results[document] = {"status": "BLOCKED", "error": error.detail}
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    for command in ("preview", "backfill", "rebuild"):
        commands.add_parser(command)
    switch = commands.add_parser("mode")
    switch.add_argument("value", choices=("active", "rollback"))
    args = parser.parse_args()
    engine, root, mode, endpoint, profile = _runtime()
    if args.command == "mode":
        mode.write(args.value)
        if args.value == "rollback":
            with _worker_lock(engine, timeout=60) as drained:
                if not drained:
                    parser.exit(1, "Rollback gate is closed. Worker drain has not completed.\n")
        print(json.dumps({"mode": args.value}))
        return
    if args.command == "preview":
        print(json.dumps(migration_preview(engine)))
        return
    if args.command in {"backfill", "rebuild"}:
        with _worker_lock(engine, timeout=60) as locked:
            if not locked or not mode.active():
                parser.exit(1, "M1 staging must be active and idle before starting this operation.\n")
            result = (backfill_private_knowledge(engine) if args.command == "backfill"
                      else rebuild_private_index(engine, root, profile))
            print(json.dumps(result))
        return
    with closing(QdrantClient(url=endpoint, timeout=10)) as client:
        while True:
            result = run_worker_once(engine, root, mode, client)
            if args.once or result["results"]:
                print(json.dumps(result), flush=True)
            if args.once:
                return
            sleep(2)


if __name__ == "__main__":
    main()
