"""Characterize M3-02 without production services or the legacy worker."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.document_models import DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_dispatch import celery_sender, complete_parse_result, handoff_candidate
from app.m3_index_lifecycle import (
    PipelineProfile, RetryPolicy, begin_verification, claim_execution, complete_parse_and_enqueue,
    fail_execution, poll_dispatches, poll_expired, renew_execution, request_rebuild,
)
from app.m3_index_models import IndexDisabledDocument, IndexDisabledGeneration, IndexDispatch, IndexRequest
from app.retrieval_repository import build_index_point_id
from test_document_index_task import lab


PROFILE = PipelineProfile("legacy-parser-v1", "character-v1", "fixture_index", "fixture_embed", "d" * 64,
                          dimension=3, chunk_size=5, overlap=0)
PAST = datetime(2001, 1, 1)


@pytest.fixture
def isolated(lab):
    for model in (IndexRequest, IndexDispatch, IndexDisabledDocument, IndexDisabledGeneration):
        model.__table__.create(lab.engine)
    with Session(lab.engine) as session, session.begin():
        session.get(DocumentVersion, 11).parse_status = "RUNNING"
        session.get(DocumentProcessingRun, 21).status = "RUNNING"
    return lab


def checksum(lab):
    return sha256(lab.file.read_bytes()).hexdigest()


def accept(lab, **kwargs):
    return complete_parse_result(lab.engine, lab.directory, 11, 21, lab.file.name, PROFILE, **kwargs)


def expire(engine, candidate, field):
    with Session(engine) as session, session.begin():
        setattr(session.get(IndexDispatch, candidate.run_id), field, PAST)


def test_rollback_removes_parse_completion_candidate_and_message_intent(isolated):
    with Session(isolated.engine) as session:
        candidate = complete_parse_and_enqueue(session, 11, 21, isolated.file.name, checksum(isolated), PROFILE)
        assert session.get(IndexDispatch, candidate.run_id).state == "PENDING"
        session.rollback()
        assert session.get(DocumentProcessingRun, 21).status == "RUNNING"
        assert session.scalar(select(func.count(IndexRequest.id))) == 0
        assert session.scalar(select(func.count(IndexDispatch.run_id))) == 0
        assert session.scalar(select(func.count(DocumentIndexRun.id))) == 1
    assert poll_dispatches(isolated.engine, lambda _: pytest.fail("rolled back message")) == 0


def test_commit_without_broker_recovers_and_duplicate_completion_freezes_first_profile(isolated):
    candidate = accept(isolated)
    replay = complete_parse_result(isolated.engine, isolated.directory, 11, 21, isolated.file.name,
                                   replace(PROFILE, chunk_size=100))
    assert replay == candidate
    delivered = []

    def send(message):
        with Session(isolated.engine) as session:
            assert session.get(DocumentProcessingRun, 21).status == "SUCCESS"
            assert session.get(IndexDispatch, message.run_id).state == "SENDING"
        delivered.append(message)

    assert poll_dispatches(isolated.engine, send) == 1
    assert poll_dispatches(isolated.engine, send) == 0
    assert delivered == [candidate]
    with Session(isolated.engine) as session, session.begin():
        execution = claim_execution(session, candidate)
        assert execution.profile == PROFILE
        execution.verify_source(isolated.file.read_bytes())
        assert renew_execution(session, execution)
    with Session(isolated.engine) as session, session.begin():
        assert claim_execution(session, candidate) is None


def test_unconfirmed_broker_ack_redelivers_same_run_and_stops_at_limit(isolated):
    candidate = accept(isolated, policy=RetryPolicy(max_sends=2))
    delivered = []

    def accepted_then_timeout(message):
        delivered.append(message)
        raise TimeoutError

    assert poll_dispatches(isolated.engine, accepted_then_timeout) == 0
    with Session(isolated.engine) as session:
        assert session.get(IndexDispatch, candidate.run_id).last_error == "SEND_UNCONFIRMED"
    expire(isolated.engine, candidate, "due_at")
    assert poll_dispatches(isolated.engine, delivered.append) == 1
    assert delivered == [candidate, candidate]
    expire(isolated.engine, candidate, "due_at")
    assert poll_dispatches(isolated.engine, delivered.append) == 0
    with Session(isolated.engine) as session:
        assert session.get(IndexDispatch, candidate.run_id).last_error == "DISPATCH_EXHAUSTED"
        assert session.get(IndexRequest, candidate.request_id).state == "FAILED"
    assert delivered == [candidate, candidate]


def test_crash_after_send_claim_is_recovered(isolated):
    candidate = accept(isolated)
    delivered = []

    def crash(message):
        delivered.append(message)
        raise SystemExit

    with pytest.raises(SystemExit):
        poll_dispatches(isolated.engine, crash)
    with Session(isolated.engine) as session:
        assert session.get(IndexDispatch, candidate.run_id).state == "SENDING"
    expire(isolated.engine, candidate, "due_at")
    assert poll_dispatches(isolated.engine, delivered.append) == 1
    assert delivered == [candidate, candidate]


def test_receive_before_broker_ack_cannot_reopen_dispatch(isolated):
    candidate = accept(isolated)

    def deliver(message):
        assert handoff_candidate(isolated.engine, isolated.directory, message.request_id,
                                 message.version_id, message.run_id) == "INPUT_READY"
        raise TimeoutError

    assert poll_dispatches(isolated.engine, deliver) == 0
    assert poll_dispatches(isolated.engine, deliver) == 0
    with Session(isolated.engine) as session:
        assert session.get(IndexDispatch, candidate.run_id).state == "CLAIMED"
        assert session.get(DocumentIndexRun, candidate.run_id).status == "M3_RUNNING"


def test_expired_execution_uses_new_run_and_fences_stale_worker(isolated):
    candidate = accept(isolated, policy=RetryPolicy(max_attempts=2))
    assert poll_dispatches(isolated.engine, lambda _: None) == 1
    with Session(isolated.engine) as session, session.begin():
        old = claim_execution(session, candidate)
        assert begin_verification(session, old)
    expire(isolated.engine, candidate, "lease_until")
    with Session(isolated.engine) as session, session.begin():
        assert not renew_execution(session, old)
    replacement, = poll_expired(isolated.engine)
    assert poll_expired(isolated.engine) == []
    assert replacement.request_id == candidate.request_id
    assert build_index_point_id(replacement.run_id, "chunk") != build_index_point_id(candidate.run_id, "chunk")
    with Session(isolated.engine) as session, session.begin():
        assert session.get(DocumentIndexRun, candidate.run_id).status == "M3_ABANDONED"
        assert not begin_verification(session, old)
        assert fail_execution(session, old, "LATE_ERROR", retryable=True) is None
        assert claim_execution(session, candidate) is None
    expire(isolated.engine, replacement, "due_at")
    assert poll_dispatches(isolated.engine, lambda _: None) == 1
    with Session(isolated.engine) as session, session.begin():
        assert claim_execution(session, replacement)
    expire(isolated.engine, replacement, "lease_until")
    assert poll_expired(isolated.engine) == []
    with Session(isolated.engine) as session:
        assert session.get(IndexRequest, candidate.request_id).state == "FAILED"
        assert session.scalar(select(func.count(IndexDispatch.run_id))) == 2


def test_rebuild_idempotency_and_new_version_stale_candidate(isolated):
    original = accept(isolated)
    with Session(isolated.engine) as session, session.begin():
        second = request_rebuild(session, 1, 11, 21, checksum(isolated), PROFILE, "explicit-rebuild")
        assert request_rebuild(session, 1, 11, 21, checksum(isolated), PROFILE, "explicit-rebuild") == second
        with pytest.raises(ValueError, match="different binding"):
            request_rebuild(session, 1, 11, 21, checksum(isolated), replace(PROFILE, chunk_size=6), "explicit-rebuild")
        assert request_rebuild(session, 2, 11, 21, checksum(isolated), PROFILE, "no-authority") is None
        assert second.request_id != original.request_id
        assert session.get(IndexRequest, original.request_id).state == "SUPERSEDED"
        session.add(DocumentVersion(document_id=1, version_number=2, storage_path="v2", original_filename="v2.txt",
                                    sha256="v2", file_size=2, parse_status="PENDING"))
    assert poll_dispatches(isolated.engine, lambda _: pytest.fail("obsolete version delivered")) == 0
    with Session(isolated.engine) as session:
        assert session.get(IndexRequest, second.request_id).state == "SUPERSEDED"


def test_changed_parse_snapshot_never_reaches_verifying(isolated):
    candidate = accept(isolated)
    assert poll_dispatches(isolated.engine, lambda _: None) == 1
    isolated.file.write_bytes(b"different artifact")
    with pytest.raises(ValueError, match="different binding"):
        accept(isolated)
    assert handoff_candidate(isolated.engine, isolated.directory, candidate.request_id,
                             candidate.version_id, candidate.run_id) == "REJECTED"
    with Session(isolated.engine) as session:
        assert session.get(IndexRequest, candidate.request_id).state == "FAILED"
        assert session.get(IndexDispatch, candidate.run_id).last_error == "SOURCE_SNAPSHOT_INVALID"


def test_wrong_version_with_matching_digest_never_reaches_verifying(isolated):
    isolated.file.write_text('{"document_version_id":12,"segments":[]}', encoding="utf-8")
    candidate = accept(isolated)
    assert poll_dispatches(isolated.engine, lambda _: None) == 1
    assert handoff_candidate(isolated.engine, isolated.directory, candidate.request_id,
                             candidate.version_id, candidate.run_id) == "REJECTED"


def test_run_configuration_cannot_drift_from_request_profile(isolated):
    candidate = accept(isolated)
    assert poll_dispatches(isolated.engine, lambda _: None) == 1
    with Session(isolated.engine) as session, session.begin():
        session.get(DocumentIndexRun, candidate.run_id).chunk_size = 6
    with Session(isolated.engine) as session, session.begin():
        assert claim_execution(session, candidate) is None
        assert session.get(IndexDispatch, candidate.run_id).last_error == "RUN_PROFILE_MISMATCH"


def test_celery_adapter_requires_dedicated_queue_and_sends_only_identity(isolated):
    sent = []

    class Broker:
        def send_task(self, name, **options):
            sent.append((name, options))

    with pytest.raises(ValueError, match="dedicated queue"):
        celery_sender(Broker(), queue="celery")
    candidate = accept(isolated)
    assert poll_dispatches(isolated.engine, celery_sender(Broker(), queue="m3-index-fixture")) == 1
    assert sent == [("orderflow.m3.index_candidate", {
        "args": (candidate.request_id, candidate.version_id, candidate.run_id), "queue": "m3-index-fixture",
        "retry": False, "ignore_result": True,
    })]
