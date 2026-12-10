"""Write, verify and publish an isolated M3 candidate."""

from dataclasses import asdict, dataclass
import math

from qdrant_client import models
from qdrant_client.http.exceptions import ApiException
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, aliased

from app.document_models import Document, DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_lifecycle import (
    PipelineProfile, _digest, _owned_execution, _run_settings, _stop, begin_verification,
    fail_execution, renew_execution,
)
from app.m3_index_models import (
    IndexDisabledDocument, IndexDisabledGeneration, IndexDispatch, IndexManifest, IndexPublication, IndexRequest,
)
from app.rag_ingest import build_document_chunks
from app.retrieval_repository import build_index_point_id, ensure_document_collection


BATCH_SIZE = 128


class CandidateLost(Exception):
    """The execution may no longer make progress."""


class VerificationFailed(Exception):
    """Qdrant did not return the expected generation."""


def _vector_valid(vector, dimension):
    return (isinstance(vector, (list, tuple)) and len(vector) == dimension
            and all(type(value) in (float, int) and abs(value) <= 3.40282347e38
                    and math.isfinite(value) for value in vector)
            and any(vector))


def _binding(request, user_id, run_id):
    return {
        "schema": 1,
        "run_id": run_id,
        "request_id": request.id,
        "version_id": request.version_id,
        "user_id": user_id,
        "source_id": request.source_id,
        "source_path": request.source_path,
        "source_sha256": request.source_sha256,
        "profile_sha256": request.profile_sha256,
    }


def _run_matches(run, profile):
    return _run_settings(profile) == (
        run.collection_name, run.model_name, run.model_digest, run.dimension, run.chunk_size, run.overlap,
    )


def _snapshot_matches(request, run, source, profile):
    return (source is not None and source.id == request.source_id and source.status == "SUCCESS"
            and run.source_processing_run_id == source.id
            and run.document_version_id == request.version_id == source.document_version_id
            and source.result_path == request.source_path and _digest(asdict(profile)) == request.profile_sha256
            and request.profile == asdict(profile) and _run_matches(run, profile))


def _manifest_points(record, request, run, source, user_id, profile):
    body = record.manifest
    if (not isinstance(body, dict) or _digest(body) != record.sha256
            or any(body.get(key) != value for key, value in _binding(request, user_id, run.id).items())
            or not _snapshot_matches(request, run, source, profile)):
        return None
    points = body.get("points")
    if not isinstance(points, dict) or not points or len(points) != body.get("point_count") or len(points) != run.chunk_count:
        return None
    return points


def _owner(session, version_id):
    return session.scalar(select(Document.user_id).join(DocumentVersion).where(
        DocumentVersion.id == version_id,
    ).with_for_update())


def _prepare_manifest(engine, execution, chunks):
    with Session(engine) as session, session.begin():
        rows = _owned_execution(session, execution)
        if rows is None or rows[1].status != "M3_RUNNING":
            return None
        request, run, _, _ = rows
        source = session.get(DocumentProcessingRun, request.source_id, with_for_update=True)
        if (not _snapshot_matches(request, run, source, execution.profile)
                or (request.source_path, request.source_sha256) != (execution.source_path, execution.source_sha256)
                or session.get(IndexManifest, run.id) is not None):
            return None
        owner = _owner(session, request.version_id)
        payloads = {
            build_index_point_id(run.id, chunk["chunk_id"]): {
                **chunk, "user_id": owner, "index_run_id": run.id, "source_processing_run_id": request.source_id,
                "profile_sha256": request.profile_sha256,
            }
            for chunk in chunks
        }
        if len(payloads) != len(chunks):
            raise VerificationFailed("duplicate point ID in manifest")
        manifest = {
            **_binding(request, owner, run.id),
            "point_count": len(payloads),
            "points": {point_id: _digest(payload) for point_id, payload in payloads.items()},
        }
        digest = _digest(manifest)
        session.add(IndexManifest(run_id=run.id, manifest=manifest, sha256=digest))
        run.chunk_count = len(payloads)
    return payloads, manifest, digest


def _renew(engine, execution):
    with Session(engine) as session, session.begin():
        renewed = renew_execution(session, execution)
    if not renewed:
        raise CandidateLost


def _write(engine, execution, client, embed, payloads):
    profile = execution.profile
    _renew(engine, execution)
    ensure_document_collection(client, profile.collection_name, profile.model_name, profile.model_digest,
                               profile.dimension)
    entries = list(payloads.items())
    for start in range(0, len(entries), BATCH_SIZE):
        batch = entries[start:start + BATCH_SIZE]
        _renew(engine, execution)
        vectors = list(embed(profile, [payload["text"] for _, payload in batch]))
        if len(vectors) != len(batch) or not all(_vector_valid(vector, profile.dimension) for vector in vectors):
            raise VerificationFailed("invalid embedding batch")
        points = [
            models.PointStruct(id=point_id, payload=payload, vector=list(vector))
            for (point_id, payload), vector in zip(batch, vectors, strict=True)
        ]
        _renew(engine, execution)
        result = client.upsert(profile.collection_name, points=points, wait=True)
        if result.status != models.UpdateStatus.COMPLETED:
            raise VerificationFailed("Qdrant write completion was not confirmed")
    with Session(engine) as session, session.begin():
        # After this transition the only permitted external calls are reads.
        sealed = begin_verification(session, execution)
    if not sealed:
        raise CandidateLost


def _verify(engine, execution, client, manifest):
    expected = manifest["points"]
    seen = set()
    generation = models.Filter(must=[
        models.FieldCondition(key="index_run_id", match=models.MatchValue(value=execution.candidate.run_id)),
    ])
    offset = None
    while True:
        _renew(engine, execution)
        points, next_offset = client.scroll(
            execution.profile.collection_name, scroll_filter=generation, offset=offset, limit=BATCH_SIZE,
            with_payload=True, with_vectors=True, consistency="all",
        )
        for point in points:
            point_id = str(point.id)
            if (point_id in seen or point_id not in expected or not isinstance(point.payload, dict)
                    or _digest(point.payload) != expected[point_id]
                    or not _vector_valid(point.vector, execution.profile.dimension)):
                raise VerificationFailed("unexpected ID, payload or vector")
            seen.add(point_id)
        if next_offset is None:
            break
        if not points or next_offset == offset:
            raise VerificationFailed("Qdrant scroll did not advance")
        offset = next_offset
    if len(seen) != len(expected):
        raise VerificationFailed("missing point IDs")


def _publish(engine, execution, digest):
    with Session(engine) as session, session.begin():
        rows = _owned_execution(session, execution)
        if rows is None or rows[1].status != "M3_VERIFYING":
            return False
        request, run, dispatch, now = rows
        source = session.get(DocumentProcessingRun, request.source_id, with_for_update=True)
        record = session.get(IndexManifest, run.id, with_for_update=True)
        owner = _owner(session, request.version_id)
        if (record is None or record.verified_at is not None or record.sha256 != digest
                or not isinstance(record.manifest, dict)
                or _digest(record.manifest) != digest
                or any(record.manifest.get(key) != value for key, value in _binding(request, owner, run.id).items())
                or record.manifest.get("point_count") != run.chunk_count
                or request.state != "VERIFYING" or not _snapshot_matches(request, run, source, execution.profile)):
            return False
        pointer = session.get(IndexPublication, request.version_id, with_for_update=True)
        if pointer is None:
            pointer = IndexPublication(version_id=request.version_id)
            session.add(pointer)
        pointer.run_id = run.id
        pointer.manifest_sha256 = digest
        record.verified_at = now
        run.indexed_count = record.manifest["point_count"]
        request.state = "PUBLISHED"
        _stop(run, dispatch, "M3_PUBLISHED", None, now)
    return True


def _committed(engine, run_id, digest):
    # A newer version or generation can supersede this pointer after a commit.
    # A durable receipt for this run still resolves its historical outcome.
    with Session(engine) as session:
        return session.scalar(select(IndexManifest.run_id).join(
            DocumentIndexRun, DocumentIndexRun.id == IndexManifest.run_id,
        ).where(IndexManifest.run_id == run_id, IndexManifest.sha256 == digest,
                IndexManifest.verified_at.is_not(None), DocumentIndexRun.status == "M3_PUBLISHED")) is not None


def process_candidate(engine, client, embed, execution, parsed):
    """Run once for a claimed execution. The injected embedder must honor the pinned profile."""
    try:
        profile = execution.profile
        chunks = build_document_chunks(parsed, profile.chunk_size, profile.overlap)
        if not chunks:
            with Session(engine) as session, session.begin():
                fail_execution(session, execution, "EMPTY_GENERATION", retryable=False)
            return "REJECTED"
        prepared = _prepare_manifest(engine, execution, chunks)
        if prepared is None:
            return "STALE"
        payloads, manifest, digest = prepared
        _write(engine, execution, client, embed, payloads)
        for attempt in range(2):
            _verify(engine, execution, client, manifest)
            try:
                return "PUBLISHED" if _publish(engine, execution, digest) else "STALE"
            except DBAPIError:
                if _committed(engine, execution.candidate.run_id, digest):
                    return "PUBLISHED"
                if attempt:
                    raise
    except CandidateLost:
        return "STALE"
    except (ApiException, VerificationFailed, ValueError, RuntimeError) as error:
        # SQL exceptions are deliberately left to the lease recovery path.
        code = "VECTOR_REJECTED" if isinstance(error, VerificationFailed) else "VECTOR_PIPELINE_ERROR"
        with Session(engine) as session, session.begin():
            fail_execution(session, execution, code, retryable=True)
        return "REJECTED"


@dataclass(frozen=True)
class PublishedGeneration:
    version_id: int
    run_id: int
    source_id: int
    profile: PipelineProfile
    point_digests: dict[str, str]


def published_generations(engine, user_id):
    """Take a fresh eligibility snapshot of the caller's latest knowledge versions."""
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("expected a valid user ID")
    newest = aliased(DocumentVersion)
    latest_version = select(newest.id).where(newest.document_id == Document.id).order_by(
        newest.version_number.desc(), newest.id.desc(),
    ).limit(1).correlate(Document).scalar_subquery()
    query = (
        select(DocumentIndexRun, IndexRequest, DocumentProcessingRun, IndexManifest)
        .select_from(Document)
        .join(IndexPublication, IndexPublication.version_id == latest_version)
        .join(DocumentIndexRun, DocumentIndexRun.id == IndexPublication.run_id)
        .join(IndexManifest, IndexManifest.run_id == DocumentIndexRun.id)
        .join(IndexDispatch, IndexDispatch.run_id == DocumentIndexRun.id)
        .join(IndexRequest, IndexRequest.id == IndexDispatch.request_id)
        .join(DocumentProcessingRun, DocumentProcessingRun.id == DocumentIndexRun.source_processing_run_id)
        .outerjoin(IndexDisabledDocument, IndexDisabledDocument.document_id == Document.id)
        .outerjoin(IndexDisabledGeneration, IndexDisabledGeneration.run_id == DocumentIndexRun.id)
        .where(Document.user_id == user_id, Document.purpose == "KNOWLEDGE",
               IndexDisabledDocument.document_id.is_(None), IndexDisabledGeneration.run_id.is_(None),
               DocumentIndexRun.document_version_id == IndexPublication.version_id,
               DocumentIndexRun.status == "M3_PUBLISHED", IndexRequest.state == "PUBLISHED",
               IndexRequest.current_run_id == DocumentIndexRun.id, IndexDispatch.state == "CLOSED",
               IndexManifest.verified_at.is_not(None), IndexManifest.sha256 == IndexPublication.manifest_sha256)
    )
    with Session(engine) as session:
        generations = []
        for run, request, source, record in session.execute(query):
            try:
                profile = PipelineProfile(**request.profile)
            except (TypeError, ValueError):
                continue
            points = _manifest_points(record, request, run, source, user_id, profile)
            if points is None or run.indexed_count != run.chunk_count:
                continue
            generations.append(PublishedGeneration(run.document_version_id, run.id, source.id, profile, points))
    return generations


def published_filter(engine, user_id, collection_name):
    """Return paired Qdrant conditions, or None when the caller should skip search."""
    pairs = [
        models.Filter(must=[
            models.FieldCondition(key="document_version_id", match=models.MatchValue(value=generation.version_id)),
            models.FieldCondition(key="index_run_id", match=models.MatchValue(value=generation.run_id)),
        ])
        for generation in published_generations(engine, user_id)
        if generation.profile.collection_name == collection_name
    ]
    if not pairs:
        return None
    return models.Filter(
        must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))],
        should=pairs,
    )


def recheck_published_hits(engine, user_id, collection_name, hits):
    """Re-read current SQL eligibility and exact payloads before using hits as evidence."""
    scope = {(generation.version_id, generation.run_id): generation.point_digests
             for generation in published_generations(engine, user_id)
             if generation.profile.collection_name == collection_name}
    accepted = []
    for hit in hits:
        payload = hit.payload
        if not isinstance(payload, dict):
            continue
        version_id, run_id = payload.get("document_version_id"), payload.get("index_run_id")
        if type(version_id) is not int or type(run_id) is not int:
            continue
        expected = scope.get((version_id, run_id))
        if expected is not None and expected.get(str(hit.id)) == _digest(payload):
            accepted.append(hit)
    return accepted
