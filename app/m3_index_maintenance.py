"""Owner-initiated SQL disablement and read-only operator reconciliation."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.document_models import Document, DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_lifecycle import PipelineProfile, _digest, _lock_document_version, _now
from app.m3_index_models import (
    IndexDisabledDocument, IndexDisabledGeneration, IndexDispatch, IndexManifest, IndexPublication, IndexRequest,
)
from app.m3_index_publication import _manifest_points, _vector_valid


def _valid_id(value):
    return type(value) is int and 0 < value <= 2**31 - 1


def disable_document(engine, user_id, document_id):
    """Withdraw a knowledge document and fence its current and future candidates."""
    if not all(map(_valid_id, (user_id, document_id))):
        raise ValueError("expected positive owner and document IDs")
    with Session(engine) as session, session.begin():
        document = session.get(Document, document_id, with_for_update=True)
        if document is None or document.user_id != user_id or document.purpose != "KNOWLEDGE":
            return False
        if session.get(IndexDisabledDocument, document.id) is None:
            session.add(IndexDisabledDocument(document_id=document.id, actor_user_id=user_id,
                                              disabled_at=_now(session)))
    return True


def disable_published_generation(engine, user_id, version_id, expected_run_id):
    """Withdraw the exact published generation the owner selected."""
    if not all(map(_valid_id, (user_id, version_id, expected_run_id))):
        raise ValueError("expected positive owner, version and run IDs")
    with Session(engine) as session, session.begin():
        document, _, latest = _lock_document_version(session, version_id)
        if not latest or document.user_id != user_id or document.purpose != "KNOWLEDGE":
            return False
        pointer = session.get(IndexPublication, version_id, with_for_update=True)
        if pointer is None or pointer.run_id != expected_run_id:
            return False
        run = session.get(DocumentIndexRun, expected_run_id, with_for_update=True)
        if run is None or run.document_version_id != version_id or run.status != "M3_PUBLISHED":
            return False
        if session.get(IndexDisabledGeneration, run.id, with_for_update=True) is None:
            session.add(IndexDisabledGeneration(run_id=run.id, actor_user_id=user_id, disabled_at=_now(session)))
    return True


@dataclass(frozen=True)
class Finding:
    code: str
    document_id: int | None
    version_id: int | None
    run_id: int | None
    point_id: str | None
    detail: str | None


@dataclass
class ReconciliationReport:
    collection_name: str
    observed_at: datetime
    counts: Counter[str] = field(default_factory=Counter)
    samples: dict[str, list[Finding]] = field(default_factory=dict)
    runs_scanned: int = 0
    points_scanned: int = 0


@dataclass(frozen=True)
class _Run:
    document_id: int
    version_id: int
    run_id: int
    dimension: int
    points: dict[str, str] | None
    verified: bool
    retained_reason: str | None


def _dispatch_timing(dispatch, now):
    if dispatch is None:
        return None
    if dispatch.state == "CLAIMED":
        return "EXPIRED_EXECUTION" if dispatch.lease_until is not None and dispatch.lease_until <= now else None
    if dispatch.due_at is not None and dispatch.due_at <= now:
        return {"PENDING": "DUE_DISPATCH", "SENDING": "EXPIRED_SEND",
                "DISPATCHED": "EXPIRED_CLAIM_WAIT"}.get(dispatch.state)
    return None


def _sql_inventory(engine, collection_name, page_size, add):
    newest = aliased(DocumentVersion)
    latest_version = select(newest.id).where(newest.document_id == Document.id).order_by(
        newest.version_number.desc(), newest.id.desc(),
    ).limit(1).correlate(Document).scalar_subquery()
    query = (
        select(DocumentIndexRun, DocumentVersion.document_id, Document.user_id, latest_version.label("latest_id"),
               IndexManifest, IndexRequest, DocumentProcessingRun, IndexPublication, IndexDispatch,
               IndexDisabledDocument.document_id, IndexDisabledGeneration.run_id)
        .select_from(DocumentIndexRun)
        .join(DocumentVersion, DocumentVersion.id == DocumentIndexRun.document_version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .outerjoin(IndexManifest, IndexManifest.run_id == DocumentIndexRun.id)
        .outerjoin(IndexDispatch, IndexDispatch.run_id == DocumentIndexRun.id)
        .outerjoin(IndexRequest, IndexRequest.id == IndexDispatch.request_id)
        .outerjoin(DocumentProcessingRun, DocumentProcessingRun.id == DocumentIndexRun.source_processing_run_id)
        .outerjoin(IndexPublication, IndexPublication.version_id == DocumentVersion.id)
        .outerjoin(IndexDisabledDocument, IndexDisabledDocument.document_id == Document.id)
        .outerjoin(IndexDisabledGeneration, IndexDisabledGeneration.run_id == DocumentIndexRun.id)
        .where(DocumentIndexRun.collection_name == collection_name).order_by(DocumentIndexRun.id).limit(page_size)
    )
    runs = {}
    with Session(engine) as session:
        now = _now(session)
        last_id = 0
        while rows := session.execute(query.where(DocumentIndexRun.id > last_id)).all():
            for run, document_id, owner, latest_id, manifest, request, source, pointer, dispatch, stopped_doc, stopped_run in rows:
                expected = None
                if manifest is not None:
                    try:
                        profile = PipelineProfile(**request.profile) if request is not None else None
                    except (TypeError, ValueError):
                        profile = None
                    if profile is not None:
                        expected = _manifest_points(manifest, request, run, source, owner, profile)
                published = run.status == "M3_PUBLISHED"
                verified = published and expected is not None and manifest.verified_at is not None
                retained = None
                if stopped_doc is not None:
                    retained = "DOCUMENT_DISABLED"
                elif stopped_run is not None:
                    retained = "GENERATION_DISABLED"
                elif run.status in {"M3_ABANDONED", "M3_FAILED"}:
                    retained = run.status
                elif published and (run.document_version_id != latest_id or
                                    (pointer is not None and pointer.run_id != run.id)):
                    retained = "SUPERSEDED"
                evidence = _Run(document_id, run.document_version_id, run.id, run.dimension, expected, verified, retained)
                runs[run.id] = evidence
                if (manifest is not None and expected is None) or (published and not verified):
                    add("INVALID_MANIFEST", evidence)
                if published and (pointer is None or (pointer.run_id == run.id and (
                        not verified or pointer.manifest_sha256 != manifest.sha256
                        or dispatch is None or dispatch.state != "CLOSED" or request.state != "PUBLISHED"
                        or request.current_run_id != run.id or run.chunk_count != run.indexed_count))):
                    add("INVALID_PUBLICATION", evidence)
                timing = _dispatch_timing(dispatch, now)
                if timing is not None:
                    add(timing, evidence, detail=retained)
            last_id = rows[-1][0].id
    return now, runs


def _lookup_outside_inventory(engine, run_ids):
    if not run_ids:
        return {}
    with Session(engine) as session:
        return dict(session.execute(select(DocumentIndexRun.id, DocumentIndexRun.collection_name)
                                    .where(DocumentIndexRun.id.in_(run_ids))).all())


def _payload_run_id(point):
    value = point.payload.get("index_run_id") if isinstance(point.payload, dict) else None
    return value if _valid_id(value) else None


def _scan_points(engine, client, report, runs, page_size, add):
    expected = {}
    for run in runs.values():
        for point_id, digest in (run.points or {}).items():
            if point_id in expected:
                raise RuntimeError("SQL manifests disagree about point ownership")
            expected[point_id] = (run, digest)

    missing = {point_id for point_id, (run, _) in expected.items() if run.verified}
    if not client.collection_exists(report.collection_name):
        add("COLLECTION_MISSING")
    else:
        offset, visited_offsets = None, set()
        while True:
            points, next_offset = client.scroll(report.collection_name, offset=offset, limit=page_size,
                                                with_payload=True, with_vectors=True, consistency="all")
            report.points_scanned += len(points)
            unresolved = {_payload_run_id(point) for point in points if str(point.id) not in expected}
            outside = _lookup_outside_inventory(engine, unresolved.difference(runs, {None}))
            for point in points:
                point_id = str(point.id)
                if point_id in expected:
                    run, digest = expected[point_id]
                    missing.discard(point_id)
                    if not isinstance(point.payload, dict) or _digest(point.payload) != digest:
                        add("PAYLOAD_MISMATCH", run, point_id)
                    if not _vector_valid(point.vector, run.dimension):
                        add("VECTOR_INVALID", run, point_id)
                    if run.retained_reason:
                        add("RETAINED_POINT", run, point_id, detail=run.retained_reason)
                else:
                    claim = _payload_run_id(point)
                    run = runs.get(claim)
                    if run is not None:
                        add("EXTRA_POINT" if run.points is not None else "UNKNOWN_SOURCE", run, point_id)
                    elif claim is None:
                        add("UNKNOWN_SOURCE", point_id=point_id)
                    elif claim not in outside:
                        add("ORPHAN_POINT", point_id=point_id, claimed_run_id=claim)
                    else:
                        code = "RUN_OUTSIDE_SNAPSHOT" if outside[claim] == report.collection_name else "WRONG_COLLECTION"
                        add(code, point_id=point_id, claimed_run_id=claim)
            if next_offset is None:
                break
            if not points or next_offset in visited_offsets:
                raise RuntimeError("Qdrant scroll did not advance")
            visited_offsets.add(next_offset)
            offset = next_offset

    for point_id in sorted(missing):
        add("MISSING_POINT", expected[point_id][0], point_id)


def reconcile_collection(engine, client, collection_name, *, page_size=128, sample_limit=20):
    """Inventory one operator-selected collection using SQL SELECT and Qdrant reads only."""
    if not isinstance(collection_name, str) or not collection_name.strip():
        raise ValueError("a collection name is required")
    if type(page_size) is not int or not 1 <= page_size <= 256:
        raise ValueError("invalid page size")
    if type(sample_limit) is not int or not 0 <= sample_limit <= 100:
        raise ValueError("invalid sample limit")

    counts = Counter()
    samples: dict[str, list[Finding]] = {}

    def add(code, run=None, point_id=None, *, detail=None, claimed_run_id=None):
        counts[code] += 1
        examples = samples.setdefault(code, [])
        if len(examples) < sample_limit:
            examples.append(Finding(code, run.document_id if run else None, run.version_id if run else None,
                                    run.run_id if run else claimed_run_id, point_id, detail))

    observed_at, runs = _sql_inventory(engine, collection_name, page_size, add)
    report = ReconciliationReport(collection_name, observed_at, counts, samples, runs_scanned=len(runs))
    _scan_points(engine, client, report, runs, page_size, add)
    return report
