"""Isolated M3-02 transitions; no broker or vector I/O inside SQL transactions."""

from dataclasses import asdict, dataclass
from datetime import timedelta
from hashlib import sha256
import json
import re
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.document_models import Document, DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_models import IndexDisabledDocument, IndexDispatch, IndexRequest


@dataclass(frozen=True)
class PipelineProfile:
    parser_version: str
    chunker_version: str
    collection_name: str
    model_name: str
    model_digest: str
    dimension: int
    chunk_size: int
    overlap: int
    input_protocol: str = "legacy-segments-v1"
    contract_version: str = "m3-02-v1"

    def __post_init__(self):
        for value, limit in ((self.parser_version, 100), (self.chunker_version, 100),
                             (self.collection_name, 255), (self.model_name, 255)):
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError("invalid profile field")
        _check_digest(self.model_digest)
        if (any(type(value) is not int for value in (self.dimension, self.chunk_size, self.overlap))
                or self.dimension < 1 or not 0 <= self.overlap < self.chunk_size
                or self.input_protocol != "legacy-segments-v1" or self.contract_version != "m3-02-v1"):
            raise ValueError("unsupported profile")


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    max_sends: int = 4
    backoff_seconds: int = 30
    send_lease_seconds: int = 30
    claim_wait_seconds: int = 60
    execution_lease_seconds: int = 300

    def __post_init__(self):
        if any(type(value) is not int or not 1 <= value <= 86400 for value in asdict(self).values()):
            raise ValueError("retry policy values must be positive bounded integers")
        if self.max_attempts > 10 or self.max_sends > 20:
            raise ValueError("retry count exceeds operational limit")


@dataclass(frozen=True)
class Candidate:
    request_id: int
    version_id: int
    run_id: int


@dataclass(frozen=True)
class Execution:
    candidate: Candidate
    token: str
    source_path: str
    source_sha256: str
    profile: PipelineProfile

    def verify_source(self, content: bytes):
        if sha256(content).hexdigest() != self.source_sha256:
            raise ValueError("parse result no longer matches the pinned snapshot")

    def read_segments(self, content: bytes):
        self.verify_source(content)
        parsed = json.loads(content)
        if (not isinstance(parsed, dict) or type(parsed.get("document_version_id")) is not int
                or parsed["document_version_id"] != self.candidate.version_id
                or not isinstance(parsed.get("segments"), list)
                or not parsed["segments"]
                or any(not isinstance(segment, dict) or not isinstance(segment.get("text"), str)
                       or "page_number" not in segment or "paragraph_number" not in segment
                       for segment in parsed["segments"])):
            raise ValueError("parse result does not satisfy the pinned segments protocol")
        return parsed


@dataclass(frozen=True)
class SendClaim:
    candidate: Candidate
    token: str


def _check_digest(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("expected lowercase SHA-256")


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _now(session):
    clock = func.utc_timestamp() if session.get_bind().dialect.name == "mysql" else func.current_timestamp()
    return session.scalar(select(clock))


def _run_settings(profile):
    return (profile.collection_name, profile.model_name, profile.model_digest, profile.dimension,
            profile.chunk_size, profile.overlap)


def _latest_request(session, version_id):
    return session.scalar(select(IndexRequest).where(IndexRequest.version_id == version_id)
                          .order_by(IndexRequest.id.desc()).limit(1).with_for_update()
                          .execution_options(populate_existing=True))


def _lock_document_version(session, version_id):
    document_id = session.scalar(select(DocumentVersion.document_id).where(DocumentVersion.id == version_id))
    if document_id is None:
        return None, None, False
    document = session.get(Document, document_id, with_for_update=True, populate_existing=True)
    if document is None:
        return None, None, False
    latest_id = session.scalar(select(DocumentVersion.id).where(DocumentVersion.document_id == document.id)
                               .order_by(DocumentVersion.version_number.desc(), DocumentVersion.id.desc())
                               .limit(1).with_for_update())
    version = session.get(DocumentVersion, version_id, with_for_update=True, populate_existing=True)
    return document, version, latest_id == version_id


def _document_disabled(session, document_id):
    # Must be a current read after taking the document lock on MySQL.
    return session.scalar(select(IndexDisabledDocument.document_id)
                          .where(IndexDisabledDocument.document_id == document_id).with_for_update()) is not None


def _new_attempt(session, request, attempt, due_at):
    profile = PipelineProfile(**request.profile)
    run = DocumentIndexRun(document_version_id=request.version_id, source_processing_run_id=request.source_id,
                           collection_name=profile.collection_name, model_name=profile.model_name,
                           model_digest=profile.model_digest, dimension=profile.dimension,
                           chunk_size=profile.chunk_size, overlap=profile.overlap, status="M3_PENDING")
    session.add(run)
    session.flush()
    request.current_run_id = run.id
    session.add(IndexDispatch(run_id=run.id, request_id=request.id, attempt=attempt, state="PENDING",
                              send_count=0, due_at=due_at))
    session.flush()
    return Candidate(request.id, request.version_id, run.id)


def _stop(run, dispatch, status, error, now):
    run.status = status
    run.finished_at = now
    run.error_message = error
    dispatch.state = "CLOSED"
    dispatch.due_at = dispatch.lease_until = None
    dispatch.send_token = dispatch.execution_token = None
    dispatch.last_error = error


def _supersede(session, request, now):
    run = session.get(DocumentIndexRun, request.current_run_id, with_for_update=True, populate_existing=True)
    dispatch = session.get(IndexDispatch, run.id, with_for_update=True, populate_existing=True)
    if run.status in {"M3_PENDING", "M3_RUNNING", "M3_VERIFYING"}:
        _stop(run, dispatch, "M3_ABANDONED", "SUPERSEDED", now)
        request.state = "SUPERSEDED"


def _request(session, version, source, source_sha256, profile, policy, application_id):
    _check_digest(source_sha256)
    if (source is None or source.document_version_id != version.id or source.status != "SUCCESS"
            or not source.result_path or not source.result_path.strip()):
        raise ValueError("index request requires a successful parse of the same version")
    if application_id is not None and (not isinstance(application_id, str) or
                                       not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", application_id)):
        raise ValueError("invalid rebuild application ID")
    snapshot = asdict(profile)
    profile_hash = _digest(snapshot)
    intent_key = _digest(["auto", source.id] if application_id is None else ["manual", application_id])
    current = _latest_request(session, version.id)
    previous = session.scalar(select(IndexRequest).where(IndexRequest.version_id == version.id,
                                                            IndexRequest.intent_key == intent_key)
                              .with_for_update().execution_options(populate_existing=True))
    if previous is not None:
        if (previous.source_id, previous.source_path, previous.source_sha256) != (
                source.id, source.result_path, source_sha256) or (
                application_id is not None and previous.profile_sha256 != profile_hash):
            raise ValueError("index intent already exists with a different binding")
        return Candidate(previous.id, version.id, previous.current_run_id)

    now = _now(session)
    if current is not None:
        _supersede(session, current, now)
    request = IndexRequest(version_id=version.id, source_id=source.id, source_path=source.result_path,
                           source_sha256=source_sha256, intent_key=intent_key, profile=snapshot,
                           profile_sha256=profile_hash, policy=asdict(policy), state="PENDING")
    session.add(request)
    session.flush()
    return _new_attempt(session, request, 1, now)


def complete_parse_and_enqueue(session, version_id, source_id, result_path, source_sha256,
                               profile, *, policy=RetryPolicy()):
    """Caller owns the commit; parse completion and automatic intent are atomic."""
    _check_digest(source_sha256)
    document, version, latest = _lock_document_version(session, version_id)
    if not latest or version is None:
        return None
    source = session.get(DocumentProcessingRun, source_id, with_for_update=True, populate_existing=True)
    if source is None or source.document_version_id != version_id:
        return None
    can_index = document.purpose == "KNOWLEDGE" and not _document_disabled(session, document.id)
    if not isinstance(result_path, str) or not result_path.strip() or len(result_path) > 500:
        raise ValueError("invalid parse result path")
    if source.status == "SUCCESS":
        if source.result_path != result_path:
            raise ValueError("parse result path changed")
        if not can_index:
            return None
        existing = session.scalar(select(IndexRequest).where(IndexRequest.version_id == version_id,
                                                               IndexRequest.intent_key == _digest(["auto", source_id]))
                                  .with_for_update())
        if existing is None:
            raise ValueError("legacy parse completion has no M3 intent")
    else:
        latest_source = session.scalar(select(DocumentProcessingRun.id)
                                       .where(DocumentProcessingRun.document_version_id == version_id)
                                       .order_by(DocumentProcessingRun.id.desc()).limit(1).with_for_update())
        if source.status != "RUNNING" or latest_source != source_id:
            return None
        source.status = version.parse_status = "SUCCESS"
        source.result_path = result_path
        source.error_message = None
        source.finished_at = _now(session)
    if not can_index:
        return None
    session.flush()
    return _request(session, version, source, source_sha256, profile, policy, None)


def request_rebuild(session, user_id, version_id, source_id, source_sha256, profile, application_id,
                    *, policy=RetryPolicy()):
    if type(user_id) is not int or user_id < 1 or application_id is None:
        raise ValueError("a rebuild requires an owner and an application ID")
    document, version, latest = _lock_document_version(session, version_id)
    if (not latest or version is None or document.user_id != user_id or document.purpose != "KNOWLEDGE"
            or _document_disabled(session, document.id)):
        return None
    source = session.get(DocumentProcessingRun, source_id, with_for_update=True, populate_existing=True)
    return _request(session, version, source, source_sha256, profile, policy, application_id)


def _lock_candidate(session, candidate):
    document, version, latest = _lock_document_version(session, candidate.version_id)
    if document is None or version is None:
        return None
    disabled = _document_disabled(session, document.id)
    request = _latest_request(session, version.id)
    if request is None or (request.id, request.current_run_id) != (candidate.request_id, candidate.run_id):
        return None
    run = session.get(DocumentIndexRun, candidate.run_id, with_for_update=True, populate_existing=True)
    if run is None or (run.document_version_id, run.source_processing_run_id) != (version.id, request.source_id):
        return None
    dispatch = session.get(IndexDispatch, run.id, with_for_update=True, populate_existing=True)
    if dispatch is None or dispatch.request_id != request.id:
        return None
    if disabled or not latest or document.purpose != "KNOWLEDGE":
        if run.status in {"M3_PENDING", "M3_RUNNING", "M3_VERIFYING"}:
            error = "DOCUMENT_DISABLED" if disabled else "VERSION_NO_LONGER_TARGET"
            _stop(run, dispatch, "M3_ABANDONED", error, _now(session))
            request.state = "SUPERSEDED"
        return None
    return request, run, dispatch


def _claim_send(session, candidate):
    rows = _lock_candidate(session, candidate)
    if rows is None:
        return None
    request, run, dispatch = rows
    now = _now(session)
    if (run.status != "M3_PENDING" or dispatch.state not in {"PENDING", "SENDING", "DISPATCHED"}
            or dispatch.due_at is None or dispatch.due_at > now):
        return None
    policy = RetryPolicy(**request.policy)
    if dispatch.send_count >= policy.max_sends:
        _stop(run, dispatch, "M3_FAILED", "DISPATCH_EXHAUSTED", now)
        request.state = "FAILED"
        return None
    token = uuid4().hex
    dispatch.state = "SENDING"
    dispatch.send_count += 1
    dispatch.send_token = token
    dispatch.due_at = now + timedelta(seconds=policy.send_lease_seconds)
    return SendClaim(candidate, token)


def _record_send(session, claim, acknowledged):
    rows = _lock_candidate(session, claim.candidate)
    if rows is None:
        return
    request, run, dispatch = rows
    if run.status != "M3_PENDING" or dispatch.state != "SENDING" or dispatch.send_token != claim.token:
        return
    policy = RetryPolicy(**request.policy)
    now = _now(session)
    dispatch.state = "DISPATCHED" if acknowledged else "PENDING"
    dispatch.send_token = None
    dispatch.last_error = None if acknowledged else "SEND_UNCONFIRMED"
    delay = policy.claim_wait_seconds if acknowledged else policy.backoff_seconds
    dispatch.due_at = now + timedelta(seconds=delay)


def poll_dispatches(engine, send, *, limit=20):
    """Poll SQL directly; the injected sender runs only after the claim commit."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid polling limit")
    with Session(engine) as session:
        due = session.execute(
            select(IndexRequest.id, IndexRequest.version_id, IndexDispatch.run_id)
            .join(IndexDispatch, IndexDispatch.run_id == IndexRequest.current_run_id)
            .where(IndexDispatch.state.in_(("PENDING", "SENDING", "DISPATCHED")),
                   IndexDispatch.due_at <= _now(session))
            .order_by(IndexDispatch.due_at, IndexDispatch.run_id).limit(limit)
        ).all()
    sent = 0
    for row in due:
        with Session(engine) as session, session.begin():
            claim = _claim_send(session, Candidate(*row))
        if claim is None:
            continue
        try:
            send(claim.candidate)
        except Exception:
            acknowledged = False
        else:
            acknowledged = True
            sent += 1
        with Session(engine) as session, session.begin():
            _record_send(session, claim, acknowledged)
    return sent


def claim_execution(session, candidate):
    rows = _lock_candidate(session, candidate)
    if rows is None:
        return None
    request, run, dispatch = rows
    if run.status != "M3_PENDING" or dispatch.send_count == 0 or dispatch.state not in {
            "PENDING", "SENDING", "DISPATCHED"}:
        return None
    if _digest(request.profile) != request.profile_sha256:
        _stop(run, dispatch, "M3_FAILED", "PROFILE_MISMATCH", _now(session))
        request.state = "FAILED"
        return None
    profile = PipelineProfile(**request.profile)
    if _run_settings(profile) != (run.collection_name, run.model_name, run.model_digest, run.dimension,
                                  run.chunk_size, run.overlap):
        _stop(run, dispatch, "M3_FAILED", "RUN_PROFILE_MISMATCH", _now(session))
        request.state = "FAILED"
        return None
    now = _now(session)
    token = uuid4().hex
    run.status = "M3_RUNNING"
    run.started_at = now
    request.state = "IN_PROGRESS"
    dispatch.state = "CLAIMED"
    dispatch.due_at = dispatch.send_token = None
    dispatch.execution_token = token
    dispatch.lease_until = now + timedelta(seconds=RetryPolicy(**request.policy).execution_lease_seconds)
    return Execution(candidate, token, request.source_path, request.source_sha256, profile)


def _owned_execution(session, execution):
    rows = _lock_candidate(session, execution.candidate)
    if rows is None:
        return None
    request, run, dispatch = rows
    now = _now(session)
    if (run.status not in {"M3_RUNNING", "M3_VERIFYING"} or dispatch.state != "CLAIMED"
            or dispatch.execution_token != execution.token or dispatch.lease_until is None
            or dispatch.lease_until <= now):
        return None
    return request, run, dispatch, now


def renew_execution(session, execution):
    rows = _owned_execution(session, execution)
    if rows is None:
        return False
    request, _, dispatch, now = rows
    dispatch.lease_until = now + timedelta(seconds=RetryPolicy(**request.policy).execution_lease_seconds)
    return True


def begin_verification(session, execution):
    """Fence the handoff to M3-03; this does not verify or publish any points."""
    rows = _owned_execution(session, execution)
    if rows is None or rows[1].status != "M3_RUNNING":
        return False
    request, run, _, _ = rows
    run.status = "M3_VERIFYING"
    request.state = "VERIFYING"
    return True


def _retry(session, request, run, dispatch, now, error, *, expired, retryable):
    _stop(run, dispatch, "M3_ABANDONED" if expired else "M3_FAILED", error, now)
    policy = RetryPolicy(**request.policy)
    if not retryable or dispatch.attempt >= policy.max_attempts:
        request.state = "FAILED"
        return None
    request.state = "RETRY_WAIT"
    return _new_attempt(session, request, dispatch.attempt + 1, now + timedelta(seconds=policy.backoff_seconds))


def fail_execution(session, execution, error, *, retryable):
    if not isinstance(error, str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,47}", error) is None:
        raise ValueError("execution failure requires a structured error code")
    rows = _owned_execution(session, execution)
    if rows is None:
        return None
    request, run, dispatch, now = rows
    return _retry(session, request, run, dispatch, now, error, expired=False, retryable=retryable)


def recover_expired(session, candidate):
    rows = _lock_candidate(session, candidate)
    if rows is None:
        return None
    request, run, dispatch = rows
    now = _now(session)
    if (run.status not in {"M3_RUNNING", "M3_VERIFYING"} or dispatch.state != "CLAIMED"
            or dispatch.lease_until is None or dispatch.lease_until > now):
        return None
    return _retry(session, request, run, dispatch, now, "LEASE_EXPIRED", expired=True, retryable=True)


def poll_expired(engine, *, limit=20):
    """Scan expired executions, including candidates waiting for verification."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid polling limit")
    with Session(engine) as session:
        expired = session.execute(
            select(IndexRequest.id, IndexRequest.version_id, IndexDispatch.run_id)
            .join(IndexDispatch, IndexDispatch.run_id == IndexRequest.current_run_id)
            .where(IndexDispatch.state == "CLAIMED", IndexDispatch.lease_until <= _now(session))
            .order_by(IndexDispatch.lease_until, IndexDispatch.run_id).limit(limit)
        ).all()
    replacements = []
    for row in expired:
        with Session(engine) as session, session.begin():
            replacement = recover_expired(session, Candidate(*row))
            if replacement is not None:
                replacements.append(replacement)
    return replacements
