"""M3-03 contract tests with SQLite and the Qdrant local client."""

from contextlib import closing
from functools import partial
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import m3_index_publication as publication
from app.document_models import Document, DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_dispatch import complete_parse_result, handoff_candidate
from app.m3_index_lifecycle import RetryPolicy, claim_execution, poll_dispatches, poll_expired, request_rebuild
from app.m3_index_models import IndexManifest, IndexPublication
from test_document_index_task import lab
from test_m3_index_lifecycle import PROFILE, accept, checksum, expire, isolated


@pytest.fixture
def integration(isolated):
    for table in (IndexManifest.__table__, IndexPublication.__table__):
        table.create(isolated.engine)
    with closing(QdrantClient(":memory:")) as client:
        isolated.client = client
        yield isolated


def rebuild(lab, name, *, policy=RetryPolicy()):
    with Session(lab.engine) as session, session.begin():
        return request_rebuild(session, 1, 11, 21, checksum(lab), PROFILE, name, policy=policy)


def embed(profile, texts):
    assert profile == PROFILE
    return [[1.0, 0.0, 0.0] for _ in texts]


def run(lab, candidate, embedding=embed):
    poll_dispatches(lab.engine, lambda _: None)
    process = partial(publication.process_candidate, lab.engine, lab.client, embedding)
    return handoff_candidate(lab.engine, lab.directory, candidate.request_id, candidate.version_id,
                             candidate.run_id, process=process)


def scope(lab):
    return [(entry.version_id, entry.run_id) for entry in publication.published_generations(lab.engine, 1)]


def hits(lab):
    condition = publication.published_filter(lab.engine, 1, PROFILE.collection_name)
    if condition is None:
        return []
    points, _ = lab.client.scroll(PROFILE.collection_name, scroll_filter=condition)
    return publication.recheck_published_hits(lab.engine, 1, PROFILE.collection_name, points)


def test_g1_remains_until_g2_publishes_and_v2_failure_hides_v1(integration, monkeypatch):
    lab = integration
    g1 = accept(lab)
    assert run(lab, g1) == "PUBLISHED"
    old_hits = hits(lab)
    assert len(old_hits) == 3
    assert publication.published_generations(lab.engine, 2) == []
    with Session(lab.engine) as session, session.begin():
        session.add(DocumentProcessingRun(id=26, document_version_id=11, status="FAILED"))
        session.get(DocumentVersion, 11).parse_status = "FAILED"
    g2_failed = rebuild(lab, "failed", policy=RetryPolicy(max_attempts=1))
    assert scope(lab) == [(11, g1.run_id)]
    assert run(lab, g2_failed, lambda *_: [[float("nan")] * 3] * 3) == "REJECTED"
    assert scope(lab) == [(11, g1.run_id)]
    g2 = rebuild(lab, "replacement")
    real_verify = publication._verify

    def check_before_commit(*args):
        real_verify(*args)
        assert scope(lab) == [(11, g1.run_id)]

    monkeypatch.setattr(publication, "_verify", check_before_commit)
    assert run(lab, g2) == "PUBLISHED"
    assert scope(lab) == [(11, g2.run_id)]
    assert {point.payload["index_run_id"] for point in hits(lab)} == {g2.run_id}
    assert publication.recheck_published_hits(lab.engine, 1, PROFILE.collection_name, old_hits) == []
    wrong_pair = SimpleNamespace(id=old_hits[0].id, payload={**old_hits[0].payload, "index_run_id": g2.run_id})
    assert publication.recheck_published_hits(lab.engine, 1, PROFILE.collection_name, [wrong_pair]) == []
    with Session(lab.engine) as session, session.begin():
        session.add(DocumentVersion(id=30, document_id=1, version_number=2, original_filename="fixture.md",
                                    storage_path="fixture.md", file_size=10, sha256="new", parse_status="PENDING"))
    assert scope(lab) == []
    with Session(lab.engine) as session, session.begin():
        session.get(DocumentVersion, 30).parse_status = "FAILED"
    assert hits(lab) == []
    with Session(lab.engine) as session, session.begin():
        session.add(DocumentProcessingRun(id=32, document_version_id=30, status="RUNNING"))
    v2_path = lab.directory / "v2.json"
    v2_path.write_text(json.dumps({**lab.parsed, "document_version_id": 30}), encoding="utf-8")
    v2 = complete_parse_result(lab.engine, lab.directory, 30, 32, v2_path.name, PROFILE)
    assert run(lab, v2, lambda *_: []) == "REJECTED"
    assert hits(lab) == []
    assert lab.client.count(PROFILE.collection_name).count == 6


@pytest.mark.parametrize("kind", ["missing", "extra", "same_count_wrong_ids", "payload", "bad_vector"])
def test_bad_qdrant_readback_cannot_publish(integration, monkeypatch, kind):
    lab = integration
    candidate = accept(lab, policy=RetryPolicy(max_attempts=1))
    upsert = lab.client.upsert
    scroll = lab.client.scroll

    def corrupt(collection, *, points, wait):
        with Session(lab.engine) as session:
            manifest = session.get(IndexManifest, candidate.run_id)
            assert manifest.verified_at is None
            assert set(manifest.manifest["points"]) == {point.id for point in points}
        wrong = models.PointStruct(id=str(uuid4()), payload=points[0].payload, vector=points[0].vector)
        if kind == "missing":
            points = points[1:]
        elif kind == "extra":
            points = [*points, wrong]
        elif kind == "same_count_wrong_ids":
            points = [wrong, *points[1:]]
        elif kind == "payload":
            points[0].payload["user_id"] = 2
        return upsert(collection, points=points, wait=wait)

    def invalid_vectors(*args, **kwargs):
        points, offset = scroll(*args, **kwargs)
        points[0].vector = [1.0, float("inf"), 0.0]
        return points, offset

    monkeypatch.setattr(lab.client, "upsert", corrupt)
    if kind == "bad_vector":
        monkeypatch.setattr(lab.client, "scroll", invalid_vectors)
    assert run(lab, candidate) == "REJECTED"
    assert scope(lab) == []
    with Session(lab.engine) as session:
        assert session.get(IndexManifest, candidate.run_id).verified_at is None
        assert session.get(DocumentIndexRun, candidate.run_id).error_message == "VECTOR_REJECTED"


def test_expired_writer_cannot_publish_and_its_late_point_cannot_override_replacement(integration, monkeypatch):
    lab = integration
    old = accept(lab)
    upsert = lab.client.upsert

    def finish_out_of_order(collection, *, points, wait):
        expire(lab.engine, old, "lease_until")
        replacement, = poll_expired(lab.engine)
        expire(lab.engine, replacement, "due_at")
        monkeypatch.setattr(lab.client, "upsert", upsert)
        assert run(lab, replacement) == "PUBLISHED"
        result = upsert(collection, points=points, wait=wait)
        assert scope(lab) == [(11, replacement.run_id)]
        return result

    monkeypatch.setattr(lab.client, "upsert", finish_out_of_order)
    assert run(lab, old) == "STALE"
    assert len(hits(lab)) == 3
    assert lab.client.count(PROFILE.collection_name).count == 6


@pytest.mark.parametrize("commit_happened", [True, False])
def test_uncertain_sql_outcome_uses_receipt_or_rechecks_without_rewrite(integration, monkeypatch, commit_happened):
    lab = integration
    candidate = accept(lab)
    publish, verify = publication._publish, publication._verify
    writes, verifies, commits = [], [], []
    upsert = lab.client.upsert

    def count_writes(*args, **kwargs):
        writes.append(1)
        return upsert(*args, **kwargs)

    def count_reads(*args):
        verifies.append(1)
        return verify(*args)

    def unclear_commit(*args):
        commits.append(1)
        if len(commits) > 1:
            return publish(*args)
        if commit_happened:
            assert publish(*args)
        raise OperationalError("COMMIT", None, RuntimeError("fixture disconnect"))

    monkeypatch.setattr(lab.client, "upsert", count_writes)
    monkeypatch.setattr(publication, "_verify", count_reads)
    monkeypatch.setattr(publication, "_publish", unclear_commit)
    assert run(lab, candidate) == "PUBLISHED"
    assert scope(lab) == [(11, candidate.run_id)]
    assert len(writes) == 1
    assert len(verifies) == len(commits) == (1 if commit_happened else 2)


def test_publish_transaction_rolls_back_pointer_and_receipt_together(integration, monkeypatch):
    lab = integration
    g1 = accept(lab)
    assert run(lab, g1) == "PUBLISHED"
    g2 = rebuild(lab, "rollback")

    def fail_before_commit(*_):
        raise OperationalError("UPDATE", None, RuntimeError("fixture disconnect"))

    monkeypatch.setattr(publication, "_stop", fail_before_commit)
    with pytest.raises(OperationalError):
        run(lab, g2)
    assert scope(lab) == [(11, g1.run_id)]
    with Session(lab.engine) as session:
        assert session.get(IndexManifest, g2.run_id).verified_at is None
        assert session.get(IndexPublication, 11).run_id == g1.run_id


def test_invalid_pointer_fails_closed_and_noncurrent_request_cannot_start(integration):
    lab = integration
    g1 = accept(lab)
    assert run(lab, g1) == "PUBLISHED"
    pending = rebuild(lab, "old-request")
    rebuild(lab, "new-request")
    poll_dispatches(lab.engine, lambda _: None)
    with Session(lab.engine) as session, session.begin():
        assert claim_execution(session, pending) is None
        session.get(IndexPublication, 11).manifest_sha256 = "0" * 64
    assert scope(lab) == []


def test_new_parse_keeps_bound_source_until_its_generation_publishes(integration, monkeypatch):
    lab = integration
    monkeypatch.setattr(publication, "BATCH_SIZE", 2)
    g1 = accept(lab)
    assert run(lab, g1) == "PUBLISHED"
    with Session(lab.engine) as session, session.begin():
        session.add(DocumentProcessingRun(id=26, document_version_id=11, status="RUNNING"))
        session.get(DocumentVersion, 11).parse_status = "RUNNING"
    assert publication.published_generations(lab.engine, 1)[0].source_id == 21
    replacement = lab.directory / "new-parse.json"
    replacement.write_text(json.dumps(lab.parsed), encoding="utf-8")
    g2 = complete_parse_result(lab.engine, lab.directory, 11, 26, replacement.name, PROFILE)
    assert publication.published_generations(lab.engine, 1)[0].source_id == 21
    assert run(lab, g2) == "PUBLISHED"
    assert publication.published_generations(lab.engine, 1)[0].source_id == 26


def test_older_request_that_verified_first_cannot_publish_after_newer_request(integration, monkeypatch):
    lab = integration
    old = accept(lab)
    verify = publication._verify

    def reverse_publish_order(*args):
        verify(*args)
        newer = rebuild(lab, "new-winner")
        monkeypatch.setattr(publication, "_verify", verify)
        assert run(lab, newer) == "PUBLISHED"

    monkeypatch.setattr(publication, "_verify", reverse_publish_order)
    assert run(lab, old) == "STALE"
    assert len(hits(lab)) == 3
    assert scope(lab)[0][1] != old.run_id
    with Session(lab.engine) as session:
        assert session.get(IndexManifest, old.run_id).verified_at is None


def test_filter_and_postcheck_require_exact_version_run_pair(integration):
    lab = integration
    g1 = accept(lab)
    assert run(lab, g1) == "PUBLISHED"
    with Session(lab.engine) as session, session.begin():
        session.add(Document(id=4, user_id=1, title="second document", purpose="KNOWLEDGE"))
        session.flush()
        session.add(DocumentVersion(id=14, document_id=4, version_number=1, original_filename="other.md",
                                    storage_path="other.md", file_size=10, sha256="other"))
        session.flush()
        session.add(DocumentProcessingRun(id=28, document_version_id=14, status="RUNNING"))
    other_path = lab.directory / "other.json"
    other_path.write_text(json.dumps({**lab.parsed, "document_version_id": 14}), encoding="utf-8")
    other = complete_parse_result(lab.engine, lab.directory, 14, 28, other_path.name, PROFILE)
    assert run(lab, other) == "PUBLISHED"
    assert set(scope(lab)) == {(11, g1.run_id), (14, other.run_id)}
    point, *_ = hits(lab)
    cross_run = other.run_id if point.payload["index_run_id"] == g1.run_id else g1.run_id
    forged = models.PointStruct(id=str(uuid4()), payload={**point.payload, "index_run_id": cross_run},
                                vector=[1.0, 0.0, 0.0])
    lab.client.upsert(PROFILE.collection_name, points=[forged], wait=True)
    query_filter = publication.published_filter(lab.engine, 1, PROFILE.collection_name)
    matched, _ = lab.client.scroll(PROFILE.collection_name, scroll_filter=query_filter)
    assert len(matched) == 6
    assert publication.recheck_published_hits(lab.engine, 1, PROFILE.collection_name, [forged]) == []
