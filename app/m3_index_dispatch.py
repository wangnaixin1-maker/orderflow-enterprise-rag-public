"""Explicit M3 dispatch adapters; the existing Celery app does not register them."""

from hashlib import sha256

from sqlalchemy.orm import Session

from app.document_paths import stored_path
from app.m3_index_lifecycle import (
    Candidate, RetryPolicy, claim_execution, complete_parse_and_enqueue, fail_execution,
)


TASK_NAME = "orderflow.m3.index_candidate"


def complete_parse_result(engine, result_root, version_id, source_id, result_path, profile,
                          *, policy=RetryPolicy()):
    """Bind the persisted artifact before opening the completion transaction."""
    content = stored_path(result_root, result_path).read_bytes()
    with Session(engine) as session, session.begin():
        return complete_parse_and_enqueue(session, version_id, source_id, result_path, sha256(content).hexdigest(),
                                          profile, policy=policy)


def celery_sender(celery, *, queue):
    if not isinstance(queue, str) or not queue.startswith("m3-index-") or len(queue) <= len("m3-index-"):
        raise ValueError("M3 requires a dedicated queue")

    def send(candidate):
        celery.send_task(TASK_NAME, args=(candidate.request_id, candidate.version_id, candidate.run_id),
                         queue=queue, retry=False, ignore_result=True)

    return send


def handoff_candidate(engine, result_root, request_id, version_id, run_id, *, process=None):
    """Claim and pin the input, then optionally run the isolated publication pipeline."""
    candidate = Candidate(request_id, version_id, run_id)
    with Session(engine) as session, session.begin():
        execution = claim_execution(session, candidate)
    if execution is None:
        return "SKIPPED"
    try:
        content = stored_path(result_root, execution.source_path).read_bytes()
        parsed = execution.read_segments(content)
    except (ValueError, OSError):
        with Session(engine) as session, session.begin():
            fail_execution(session, execution, "SOURCE_SNAPSHOT_INVALID", retryable=False)
        return "REJECTED"
    return "INPUT_READY" if process is None else process(execution, parsed)


def register_candidate_task(celery, engine, result_root, *, process=None):
    @celery.task(name=TASK_NAME, ignore_result=True)
    def consume(request_id, version_id, run_id):
        return handoff_candidate(engine, result_root, request_id, version_id, run_id, process=process)

    return consume
