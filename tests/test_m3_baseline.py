"""M3-00 characterization of the unchanged index lifecycle, offline only."""

import pytest
from sqlalchemy.orm import Session

from app import document_service
from app.document_models import DocumentIndexRun, DocumentProcessingRun, DocumentVersion
from test_document_index_task import lab


CONFIG = {
    "collection_name": "fixture_index",
    "model_name": "fixture_embed",
    "model_digest": "d" * 64,
    "dimension": 3,
}


def qualified(engine, version_id=11):
    with Session(engine) as session:
        version = session.get(DocumentVersion, version_id)
        batch_ids = [
            batch["index_run_id"]
            for batch in document_service.list_searchable_index_batches(session, 1, **CONFIG)
        ]
        reason = document_service.document_search_reason(
            session, version, purpose="KNOWLEDGE", config=tuple(CONFIG.values()),
        )
        return batch_ids, reason


def finish_old_run(lab):
    result = lab.tasks.process_document_index.run(11, 31)
    assert result["status"] == "SUCCESS"
    assert qualified(lab.engine) == ([31], "READY")


@pytest.mark.parametrize("outcome", ["failed", "success"])
def test_same_version_rebuild_hides_old_batch_before_completion(lab, outcome):
    finish_old_run(lab)
    with Session(lab.engine) as session:
        candidate = document_service.create_document_index_run(session, 1, 11, 21, **CONFIG,
                                                              chunk_size=5, overlap=0)
        candidate_id = candidate.id
        session.commit()

    assert candidate_id != 31
    assert qualified(lab.engine) == ([], "INDEX_NOT_READY")
    if outcome == "failed":
        with Session(lab.engine) as session:
            assert document_service.claim_document_index_run(session, 11, candidate_id)
            session.commit()
        assert qualified(lab.engine) == ([], "INDEX_NOT_READY")
        with Session(lab.engine) as session:
            assert document_service.fail_document_index_run(session, 11, candidate_id, "fixture")
            session.commit()
        assert qualified(lab.engine) == ([], "INDEX_NOT_READY")
    else:
        assert lab.tasks.process_document_index.run(11, candidate_id)["status"] == "SUCCESS"
        assert qualified(lab.engine) == ([candidate_id], "READY")
    with Session(lab.engine) as session:
        assert session.get(DocumentIndexRun, 31).status == "SUCCESS"


def test_same_version_reparse_has_two_independent_eligibility_gates(lab):
    finish_old_run(lab)
    with Session(lab.engine) as session:
        reparse = document_service.create_document_processing_run(session, 1, 11)
        reparse_id = reparse.id
        session.commit()
    assert qualified(lab.engine) == ([], "PARSE_NOT_READY")

    with Session(lab.engine) as session:
        assert document_service.claim_document_processing_run(session, 11, reparse_id)
        assert document_service.fail_document_processing_run(session, 11, reparse_id, "fixture")
        session.commit()
    assert qualified(lab.engine) == ([], "PARSE_NOT_READY")

    with Session(lab.engine) as session:
        retry = document_service.create_document_processing_run(session, 1, 11)
        assert document_service.claim_document_processing_run(session, 11, retry.id)
        assert document_service.complete_document_processing_run(session, 11, retry.id, "reparse.json")
        session.commit()
    assert qualified(lab.engine) == ([], "INDEX_STALE")
    with Session(lab.engine) as session:
        assert session.get(DocumentProcessingRun, 21).status == "SUCCESS"
        assert session.get(DocumentIndexRun, 31).status == "SUCCESS"


def test_new_source_version_failed_index_does_not_fall_back_to_old_version(lab):
    finish_old_run(lab)
    with Session(lab.engine) as session:
        version = document_service.create_document_version(session, 1, 1, {
            "original_filename": "v2.txt", "storage_path": "v2.txt", "file_size": 3, "sha256": "v2-fixture",
        })
        version_id = version.id
        session.commit()
    assert qualified(lab.engine, version_id) == ([], "PARSE_NOT_READY")
    with Session(lab.engine) as session:
        source = document_service.create_document_processing_run(session, 1, version_id)
        assert document_service.claim_document_processing_run(session, version_id, source.id)
        assert document_service.complete_document_processing_run(session, version_id, source.id, "v2.json")
        candidate = document_service.create_document_index_run(session, 1, version_id, source.id, **CONFIG)
        assert document_service.claim_document_index_run(session, version_id, candidate.id)
        assert document_service.fail_document_index_run(session, version_id, candidate.id, "fixture")
        session.commit()

    assert qualified(lab.engine, version_id) == ([], "INDEX_NOT_READY")
    assert qualified(lab.engine, 11) == ([], "READY")
