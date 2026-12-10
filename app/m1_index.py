"""Authorize document operations and run the M3 publication pipeline for M1."""

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from qdrant_client import models
from qdrant_client.http.exceptions import ApiException
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import m3_index_publication as publication
from app.chunk_schemas import ChunkingConfig
from app.chunking import chunk_document
from app.document_models import Document, DocumentProcessingRun, DocumentVersion
from app.document_paths import stored_path
from app.document_service import create_document_records, create_document_version
from app.m1_access import (DISABLE, WRITE, IndexScope, audit, document_binding, not_found, organization_for,
                          require_document, require_library)
from app.m1_knowledge_models import Organization, knowledge_documents
from app.m3_index_lifecycle import (
    Candidate, _claim_send, _lock_document_version, _now, _record_send, claim_execution, complete_parse_and_enqueue,
    fail_execution, request_rebuild,
)
from app.m3_index_models import IndexDisabledDocument, IndexDispatch, IndexRequest
from app.m4_lexical import ID_FIELD
from app.m4_parent_child import MAX_ARTIFACT_BYTES, PROTOCOL, ParentChildArtifact, _index_payloads, _read_artifact
from app.parent_child import build_parent_child
from app.parser_adapter import ExistingParserAdapter, MAX_SOURCE_BYTES, _MEDIA


def _source_info(filename, data):
    name = Path((filename or "").replace("\\", "/")).name
    suffix = Path(name).suffix.lower()
    if suffix not in _MEDIA or len(name) > 255:
        raise HTTPException(422, "INVALID_DOCUMENT_NAME")
    if not data or len(data) > MAX_SOURCE_BYTES:
        raise HTTPException(422, "INVALID_DOCUMENT_SIZE")
    return {"original_filename": name, "storage_path": f"{uuid4().hex}{suffix}",
            "file_size": len(data), "sha256": sha256(data).hexdigest()}


def save_version(engine, root, user_id, org_id, filename, data, *, library_id=None, title=None, document_id=None):
    info = _source_info(filename, data)
    with Session(engine) as session, session.begin():
        org, _ = organization_for(session, user_id, org_id, lock=True)
        if document_id is None:
            require_library(session, org, user_id, library_id, WRITE)
            version = create_document_records(session, user_id, title, "KNOWLEDGE", info)
            session.execute(update(knowledge_documents).where(knowledge_documents.c.id == version.document_id)
                            .values(knowledge_base_id=library_id))
        else:
            binding = require_document(session, org, user_id, document_id, roles=WRITE, lock=True)
            # The original writer resolves the version sequence under the document lock.
            version = create_document_version(session, binding.user_id, document_id, info)
        with stored_path(root, info["storage_path"]).open("xb") as stream:
            stream.write(data)
        return {"document_id": version.document_id, "version_id": version.id, "version_number": version.version_number}


def disable_document(engine, user_id, org_id, document_id):
    with Session(engine) as session, session.begin():
        org, _ = organization_for(session, user_id, org_id, lock=True)
        binding = require_document(session, org, user_id, document_id, roles=DISABLE, lock=True)
        session.add(IndexDisabledDocument(document_id=document_id, actor_user_id=user_id, disabled_at=_now(session)))
        audit(session, org.id, user_id, "DISABLE_DOCUMENT", "DOCUMENT", document_id,
              {"disabled": False}, {"disabled": True, "knowledge_base_id": binding.knowledge_base_id})


def rename_document(engine, user_id, org_id, document_id, title):
    with Session(engine) as session, session.begin():
        org, _ = organization_for(session, user_id, org_id, lock=True)
        require_document(session, org, user_id, document_id, roles=WRITE, lock=True)
        session.get(Document, document_id).title = title


def _writable_version(session, user_id, org_id, version_id, *, lock=False):
    org, _ = organization_for(session, user_id, org_id, lock=lock)
    version = session.get(DocumentVersion, version_id)
    if version is None:
        raise not_found()
    binding = require_document(session, org, user_id, version.document_id, roles=WRITE, lock=lock)
    if lock:
        _, version, latest = _lock_document_version(session, version_id)
        if not latest:
            raise HTTPException(409, "VERSION_SUPERSEDED")
    return binding, version


def _existing_request(session, binding, version_id):
    return session.scalar(select(IndexRequest).join(IndexScope, IndexScope.request_id == IndexRequest.id)
                          .where(IndexRequest.version_id == version_id, IndexScope.organization_id == binding.organization_id,
                                 IndexScope.knowledge_base_id == binding.knowledge_base_id,
                                 IndexScope.document_id == binding.document_id)
                          .order_by(IndexRequest.id.desc()).limit(1))


def _record_scope(session, candidate, binding):
    if candidate is None:
        raise HTTPException(409, "INDEX_INTENT_UNAVAILABLE")
    scope = session.get(IndexScope, candidate.request_id)
    expected = (binding.organization_id, binding.knowledge_base_id, binding.document_id)
    if scope is None:
        session.add(IndexScope(request_id=candidate.request_id, organization_id=expected[0],
                               knowledge_base_id=expected[1], document_id=expected[2]))
    elif (scope.organization_id, scope.knowledge_base_id, scope.document_id) != expected:
        raise HTTPException(409, "INDEX_SCOPE_CONFLICT")
    return asdict(candidate)


def request_index(engine, root, profile, user_id, org_id, version_id, *, rebuild_key=None):
    with Session(engine) as session:
        binding, version = _writable_version(session, user_id, org_id, version_id)
        previous = _existing_request(session, binding, version_id)
        document_id, name, digest = version.document_id, version.storage_path, version.sha256
    content = None
    if previous is None:
        if rebuild_key is not None:
            raise HTTPException(409, "REBUILD_SOURCE_UNAVAILABLE")
        try:
            canonical = ExistingParserAdapter().parse(stored_path(root, name), document_id=f"doc-{document_id}",
                                                     document_version_id=f"version-{version_id}")
            if canonical.document_ref.content_hash != f"sha256:{digest}":
                raise ValueError("original source digest changed")
            config = ChunkingConfig(max_tokens=profile.chunk_size, overlap_tokens=profile.overlap)
            chunks = chunk_document(canonical, "heading-aware", config)
            batch = build_parent_child(canonical, chunks, section_level=2)
            content = ParentChildArtifact(protocol=PROTOCOL, document_id=document_id, document_version_id=version_id,
                                          canonical=canonical, batch=batch).model_dump_json().encode("utf-8")
            if not chunks or len(content) > MAX_ARTIFACT_BYTES:
                raise ValueError("index artifact is empty or too large")
        except (ValueError, OSError):
            raise HTTPException(422, "DOCUMENT_PARSE_REJECTED") from None

    with Session(engine) as session, session.begin():
        binding, version = _writable_version(session, user_id, org_id, version_id, lock=True)
        previous = _existing_request(session, binding, version_id)
        if previous is not None:
            if rebuild_key is None:
                return _record_scope(session, Candidate(previous.id, version_id, previous.current_run_id), binding)
            return _record_scope(session, request_rebuild(session, binding.user_id, version_id, previous.source_id,
                                 previous.source_sha256, profile, str(rebuild_key)), binding)
        if content is None or (version.storage_path, version.sha256) != (name, digest):
            raise HTTPException(409, "DOCUMENT_CHANGED")
        source = DocumentProcessingRun(document_version_id=version_id, status="RUNNING", started_at=_now(session))
        session.add(source)
        session.flush()
        result_path = f"{uuid4().hex}.json"
        with stored_path(root, result_path).open("xb") as stream:
            stream.write(content)
        candidate = complete_parse_and_enqueue(session, version_id, source.id, result_path, sha256(content).hexdigest(), profile)
        return _record_scope(session, candidate, binding)


def _index_binding(session, candidate):
    scope = session.get(IndexScope, candidate.request_id)
    if scope is None or session.get(Organization, scope.organization_id, with_for_update=True) is None:
        return None
    session.get(Document, scope.document_id, with_for_update=True)
    binding = document_binding(session, scope.document_id)
    version = session.get(DocumentVersion, candidate.version_id)
    if (binding is None or binding.disabled or version is None or version.document_id != scope.document_id
            or (binding.organization_id, binding.knowledge_base_id) != (scope.organization_id, scope.knowledge_base_id)):
        return None
    return binding


def _run_candidate(engine, root, candidate, client, embed):
    with Session(engine) as session, session.begin():
        binding = _index_binding(session, candidate)
        execution = claim_execution(session, candidate) if binding is not None else None
    if execution is None:
        return "SKIPPED"
    try:
        artifact = _read_artifact(root, execution.source_path, execution.source_sha256)
        with Session(engine) as session, session.begin():
            current = _index_binding(session, candidate)
            if current is None or current != binding:
                return "STALE"
            chunks = _index_payloads(session, execution, artifact)
            for chunk in chunks:
                chunk.update(organization_id=binding.organization_id, knowledge_base_id=binding.knowledge_base_id)
            prepared = publication._prepare_manifest(session.connection(), execution, chunks)
        if prepared is None:
            return "STALE"
        payloads, manifest, digest = prepared
        publication._write(engine, execution, client, embed, payloads)
        collection = execution.profile.collection_name
        indexes = client.get_collection(collection).payload_schema or {}
        for field, kind in (("organization_id", models.PayloadSchemaType.INTEGER),
                            ("knowledge_base_id", models.PayloadSchemaType.INTEGER), (ID_FIELD, models.PayloadSchemaType.KEYWORD)):
            if field not in indexes:
                client.create_payload_index(collection, field_name=field, field_schema=kind, wait=True)
        for attempt in range(2):
            publication._verify(engine, execution, client, manifest)
            try:
                with Session(engine) as session, session.begin():
                    current = _index_binding(session, candidate)
                    committed = (current is not None and current == binding
                                 and publication._publish(session.connection(), execution, digest))
                return "PUBLISHED" if committed else "STALE"
            except DBAPIError:
                if publication._committed(engine, candidate.run_id, digest):
                    return "PUBLISHED"
                if attempt:
                    raise
    except publication.CandidateLost:
        return "STALE"
    except (ApiException, OSError, KeyError, ValueError, RuntimeError, publication.VerificationFailed):
        with Session(engine) as session, session.begin():
            fail_execution(session, execution, "SCOPED_INDEX_REJECTED", retryable=True)
        return "REJECTED"


def process_pending_indexes(engine, root, client, embed, *, limit=20):
    """Dispatch pending scoped work. This entry point is for an isolated worker."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid polling limit")
    with Session(engine) as session:
        due = session.execute(select(IndexRequest.id, IndexRequest.version_id, IndexDispatch.run_id)
                              .join(IndexScope, IndexScope.request_id == IndexRequest.id)
                              .join(IndexDispatch, IndexDispatch.run_id == IndexRequest.current_run_id)
                              .where(IndexDispatch.state.in_(("PENDING", "SENDING", "DISPATCHED")),
                                     IndexDispatch.due_at <= _now(session))
                              .order_by(IndexDispatch.due_at, IndexDispatch.run_id).limit(limit)).all()
    results = {}
    for row in due:
        candidate = Candidate(*row)
        with Session(engine) as session, session.begin():
            claim = _claim_send(session, candidate)
        if claim is not None:
            with Session(engine) as session, session.begin():
                _record_send(session, claim, True)
            results[candidate.run_id] = _run_candidate(engine, root, candidate, client, embed)
    return results
