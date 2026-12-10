"""Reconciliation and disablement contracts with SQLite and local Qdrant."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client import models
from sqlalchemy import event
from sqlalchemy.orm import Session

from app import m3_index_publication as publication
from app.document_models import DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from app.m3_index_dispatch import complete_parse_result
from app.m3_index_lifecycle import claim_execution, poll_dispatches
from app.m3_index_maintenance import disable_document, disable_published_generation, reconcile_collection
from app.m3_index_models import IndexDisabledDocument, IndexManifest, IndexPublication
from test_document_index_task import lab
from test_m3_index_lifecycle import PROFILE, accept, expire, isolated
from test_m3_index_publication import hits, integration, rebuild, run


COLLECTION = PROFILE.collection_name


def reconcile(lab, **kwargs):
    readonly = SimpleNamespace(collection_exists=lab.client.collection_exists, scroll=lab.client.scroll)
    return reconcile_collection(lab.engine, readonly, COLLECTION, **kwargs)


def stored_points(lab):
    return lab.client.scroll(COLLECTION, with_payload=True, with_vectors=True, limit=100)[0]


def test_document_disablement_revokes_old_hits_and_fences_late_publish(integration, monkeypatch):
    lab = integration
    first = accept(lab)
    assert run(lab, first) == "PUBLISHED"
    previous_hits = hits(lab)
    assert previous_hits and not disable_document(lab.engine, 2, 1)
    assert not disable_document(lab.engine, 1, 3)  # A purchase order.
    replacement = rebuild(lab, "building")
    verify = publication._verify

    def disable_after_verification(*args):
        verify(*args)
        before = stored_points(lab)
        assert disable_document(lab.engine, 1, 1)
        assert stored_points(lab) == before
        assert hits(lab) == []
        assert publication.recheck_published_hits(lab.engine, 1, COLLECTION, previous_hits) == []

    with monkeypatch.context() as patch:
        patch.setattr(publication, "_verify", disable_after_verification)
        assert run(lab, replacement) == "STALE"
    assert disable_document(lab.engine, 1, 1)  # Retry is idempotent.
    assert rebuild(lab, "after-disable") is None
    path = lab.directory / "after-disable.json"
    path.write_text(json.dumps({**lab.parsed, "document_version_id": 30}), encoding="utf-8")
    with Session(lab.engine) as session, session.begin():
        session.add(DocumentVersion(id=30, document_id=1, version_number=2, storage_path="v2.txt",
                                    original_filename="v2.txt", file_size=1, sha256="fixture-v2"))
        session.flush()
        session.add(DocumentProcessingRun(id=29, document_version_id=30, status="RUNNING"))
    assert complete_parse_result(lab.engine, lab.directory, 30, 29, path.name, PROFILE) is None
    with Session(lab.engine) as session:
        assert session.get(IndexDisabledDocument, 1).actor_user_id == 1
        assert session.get(IndexPublication, 11).run_id == first.run_id
        assert session.get(DocumentIndexRun, replacement.run_id).error_message == "DOCUMENT_DISABLED"
        assert session.get(DocumentProcessingRun, 29).status == "SUCCESS"
    report = reconcile(lab, page_size=2)
    assert report.counts["RETAINED_POINT"] == len(stored_points(lab))
    assert {row.detail for row in report.samples["RETAINED_POINT"]} == {"DOCUMENT_DISABLED"}


def test_generation_disablement_targets_the_exact_pointer(integration):
    lab = integration
    first = accept(lab)
    assert run(lab, first) == "PUBLISHED"
    second = rebuild(lab, "rebuild")
    assert not disable_published_generation(lab.engine, 2, 11, first.run_id)
    assert not disable_published_generation(lab.engine, 1, 11, second.run_id)
    assert disable_published_generation(lab.engine, 1, 11, first.run_id)
    assert disable_published_generation(lab.engine, 1, 11, first.run_id)
    assert hits(lab) == [] and len(stored_points(lab)) == 3
    assert run(lab, second) == "PUBLISHED"
    assert not disable_published_generation(lab.engine, 1, 11, first.run_id)
    assert {point.payload["index_run_id"] for point in hits(lab)} == {second.run_id}
    assert disable_published_generation(lab.engine, 1, 11, second.run_id)
    assert hits(lab) == [] and len(stored_points(lab)) == 6
    assert {row.detail for row in reconcile(lab).samples["RETAINED_POINT"]} == {"GENERATION_DISABLED"}


def test_readonly_reconciliation_compares_ids_and_redacts_payload(integration):
    lab = integration
    first = accept(lab)
    assert run(lab, first) == "PUBLISHED"
    current = rebuild(lab, "current")
    assert run(lab, current) == "PUBLISHED"
    current_hits = hits(lab)
    missing, mismatched, intact = current_hits
    lab.client.delete(COLLECTION, points_selector=[missing.id], wait=True)
    lab.client.set_payload(COLLECTION, {"index_run_id": 9991, "text": "private mismatch"},
                           points=[mismatched.id], wait=True)
    unlisted = [
        {**intact.payload, "text": "private extra"},
        {"index_run_id": 9992, "text": "private orphan"},
        {"text": "private legacy"},
        {"index_run_id": 31, "text": "legacy SQL run exists"},
    ]
    lab.client.upsert(COLLECTION, wait=True, points=[
        models.PointStruct(id=str(uuid4()), vector=[1.0, 0.0, 0.0], payload=payload) for payload in unlisted
    ])
    due = rebuild(lab, "pending")
    prior = stored_points(lab)
    sql = []

    def capture(_conn, _cursor, statement, *_args):
        sql.append(statement)

    event.listen(lab.engine, "before_cursor_execute", capture)
    try:
        report = reconcile(lab, page_size=2, sample_limit=1)
    finally:
        event.remove(lab.engine, "before_cursor_execute", capture)
    assert sql and all(statement.lstrip().startswith("SELECT") and "FOR UPDATE" not in statement for statement in sql)
    assert report.counts == {"RETAINED_POINT": 3, "MISSING_POINT": 1, "PAYLOAD_MISMATCH": 1, "EXTRA_POINT": 1,
                             "ORPHAN_POINT": 1, "UNKNOWN_SOURCE": 2, "DUE_DISPATCH": 1}
    assert report.points_scanned == len(prior) == 9
    assert report.samples["PAYLOAD_MISMATCH"][0].run_id == current.run_id
    assert report.samples["PAYLOAD_MISMATCH"][0].point_id == str(mismatched.id)
    assert report.samples["ORPHAN_POINT"][0].document_id is None
    assert report.samples["RETAINED_POINT"][0].detail == "SUPERSEDED"
    assert report.samples["DUE_DISPATCH"][0].run_id == due.run_id
    assert all(len(examples) == 1 for examples in report.samples.values())
    assert "private" not in repr(report)
    assert stored_points(lab) == prior
    assert scope_run_ids(lab) == [current.run_id]


def scope_run_ids(lab):
    return [generation.run_id for generation in publication.published_generations(lab.engine, 1)]


@pytest.mark.parametrize("timing", ["EXPIRED_SEND", "EXPIRED_CLAIM_WAIT", "EXPIRED_EXECUTION"])
def test_reconciliation_observes_timeouts_without_recovery(integration, timing):
    lab = integration
    candidate = accept(lab)
    if timing == "EXPIRED_SEND":
        from app.m3_index_lifecycle import _claim_send

        with Session(lab.engine) as session, session.begin():
            assert _claim_send(session, candidate)
    else:
        assert poll_dispatches(lab.engine, lambda _: None) == 1
    if timing == "EXPIRED_EXECUTION":
        with Session(lab.engine) as session, session.begin():
            assert claim_execution(session, candidate)
        expire(lab.engine, candidate, "lease_until")
    else:
        expire(lab.engine, candidate, "due_at")
    report = reconcile(lab)
    assert report.samples[timing][0].run_id == candidate.run_id
    assert report.counts["COLLECTION_MISSING"] == 1
    with Session(lab.engine) as session:
        assert session.get(DocumentIndexRun, candidate.run_id).status in {"M3_RUNNING", "M3_PENDING"}


def test_missing_collection_and_invalid_manifest_are_reported(integration):
    lab = integration
    candidate = accept(lab)
    assert run(lab, candidate) == "PUBLISHED"
    absent = SimpleNamespace(collection_exists=lambda _: False)
    report = reconcile_collection(lab.engine, absent, COLLECTION, sample_limit=0)
    assert report.counts == {"COLLECTION_MISSING": 1, "MISSING_POINT": 3}
    assert all(not examples for examples in report.samples.values())
    with Session(lab.engine) as session, session.begin():
        session.get(IndexManifest, candidate.run_id).sha256 = "0" * 64
        session.get(DocumentIndexRun, 31).collection_name = "another_collection"
    lab.client.upsert(COLLECTION, wait=True, points=[
        models.PointStruct(id=str(uuid4()), vector=[1.0, 0.0, 0.0], payload={"index_run_id": 31}),
    ])
    report = reconcile(lab)
    assert report.counts == {"INVALID_MANIFEST": 1, "INVALID_PUBLICATION": 1, "UNKNOWN_SOURCE": 3,
                             "WRONG_COLLECTION": 1}
    assert scope_run_ids(lab) == []
