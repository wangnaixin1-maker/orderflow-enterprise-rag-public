"""M4-02 regressions for ranks, pair scoping, and in-flight withdrawal."""

from functools import partial
import importlib
import json
from math import isclose
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.document_models import Document, DocumentProcessingRun, DocumentVersion
from app.m3_index_dispatch import complete_parse_result, handoff_candidate
from app.m3_index_lifecycle import poll_dispatches
from app.m3_index_maintenance import disable_document
from test_document_index_task import lab
from test_m3_index_lifecycle import isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical, parsed, published


@pytest.fixture
def fusion(lexical):
    return importlib.import_module("app.m4_fusion")


def hit(point, *, version=11, run=32, score=1.0):
    return {"point_id": point, "chunk_id": point, "document_version_id": version, "index_run_id": run, "score": score}


def test_per_branch_duplicates_count_once_and_compact_ranks(fusion):
    a, b, c = hit("A", score=3), hit("B", score=2), hit("C")
    actual = fusion.fuse_branches([a, a, b], [b, b, c], 20)
    assert [point["point_id"] for point in actual["dense"]] == ["A", "B"]
    assert [point["point_id"] for point in actual["bm25"]] == ["B", "C"]
    first, second, third = actual["rrf"]
    assert [point["point_id"] for point in (first, second, third)] == ["B", "A", "C"]
    assert (first["dense_rank"], first["bm25_rank"]) == (2, 1)
    assert isclose(first["rrf_score"], 1 / 62 + 1 / 61)
    assert (second["dense_rank"], second["bm25_rank"]) == (1, None)
    assert (third["dense_rank"], third["bm25_rank"]) == (None, 2)
    assert "rrf_score" not in a


def test_equal_score_ties_remain_stable(fusion):
    a, b = hit("A"), hit("B")
    first = fusion.fuse_branches([a, b], [b, a], 20)
    repeat = fusion.fuse_branches([b, a], [a, b], 20)
    assert first == repeat
    assert [entry["point_id"] for entry in first["rrf"]] == ["A", "B"]


def _raw(points, score=1.0):
    return [SimpleNamespace(id=point.id, payload=point.payload, score=score) for point in points]


def test_crossed_pairs_and_changed_payload_cannot_gain_rank(published, lexical, fusion, monkeypatch):
    lab, profile, first_points = published
    with Session(lab.engine) as session, session.begin():
        session.add(Document(id=10, user_id=1, title="second", purpose="KNOWLEDGE"))
        session.flush()
        session.add(DocumentVersion(id=50, document_id=10, version_number=1, original_filename="second.md",
                                    storage_path="second.md", file_size=1, sha256="fixed", parse_status="RUNNING"))
        session.flush()
        session.add(DocumentProcessingRun(id=51, document_version_id=50, status="RUNNING"))
    second = lab.directory / "second.json"
    second.write_text(json.dumps({**parsed("另一份合法制度"), "document_version_id": 50}), encoding="utf-8")
    candidate = complete_parse_result(lab.engine, lab.directory, 50, 51, second.name, profile)
    assert poll_dispatches(lab.engine, lambda _: None) == 1
    process = partial(lexical.process_lexical_candidate, lab.engine, lab.client,
                      lambda profile, texts: [[1., 0., 0.] for _ in texts])
    assert handoff_candidate(lab.engine, lab.directory, candidate.request_id, 50, candidate.run_id,
                             process=process) == "PUBLISHED"
    good = _raw(first_points)[0]
    crossed = SimpleNamespace(id=good.id, score=99., payload={**good.payload, "index_run_id": candidate.run_id})
    changed = SimpleNamespace(id=good.id, score=98., payload={**good.payload, "text": "bad"})
    wrong_owner = SimpleNamespace(id=good.id, score=97., payload={**good.payload, "user_id": 2})

    def batch(_collection, requests):
        assert len(requests) == 2
        for request in requests:
            allowed = [{field.key: field.match.value for field in condition.must} for condition in request.filter.should]
            assert {"document_version_id": 11, "index_run_id": good.payload["index_run_id"]} in allowed
            assert {"document_version_id": 50, "index_run_id": candidate.run_id} in allowed
        return [SimpleNamespace(points=[crossed, changed, wrong_owner, good, good]) for _ in requests]

    monkeypatch.setattr(lab.client, "query_batch_points", batch)
    result = fusion.search_fused(lab.engine, lab.client, profile, 1, "周转箱怎么用？", [1., 0., 0.])
    assert result["discarded_before_fusion"] == 6
    assert len(result["rrf"]) == 1
    assert result["rrf"][0]["point_id"] == str(good.id)
    assert (result["rrf"][0]["dense_rank"], result["rrf"][0]["bm25_rank"]) == (1, 1)


def test_stop_between_batch_and_return_revokes_eligible_candidate(published, fusion, monkeypatch):
    lab, profile, points = published

    def batch(_collection, requests):
        assert disable_document(lab.engine, 1, 1)
        return [SimpleNamespace(points=_raw(points)) for _ in requests]

    monkeypatch.setattr(lab.client, "query_batch_points", batch)
    result = fusion.search_fused(lab.engine, lab.client, profile, 1, "周转箱怎么用？", [1., 0., 0.])
    assert result["discarded_before_fusion"] == 0
    assert result["discarded_on_recheck"] == 2
    assert result["dense"] == result["bm25"] == result["rrf"] == []


def test_multi_identifier_lanes_keep_exact_missing_status(published, fusion, monkeypatch):
    lab, profile, points = published
    monkeypatch.setattr(lab.client, "query_batch_points",
                        lambda _collection, requests: [SimpleNamespace(points=_raw(points)) for _ in requests])
    result = fusion.search_fused(lab.engine, lab.client, profile, 1,
                                 "KIT-A-0100、KIT-A-010 和 KIT-A-99 都要查", [1., 0., 0.])
    assert "黄色" in result["by_identifier"]["KIT-A-0100"][0]["text"]
    assert "蓝色" in result["by_identifier"]["KIT-A-010"][0]["text"]
    assert result["missing_identifiers"] == ["KIT-A-99"]
    assert all(row["dense_rank"] == row["bm25_rank"] == 1 for row in result["rrf"])


def test_incomplete_batch_errors_without_using_partial_results(published, fusion, monkeypatch):
    lab, profile, _ = published
    monkeypatch.setattr(lab.client, "query_batch_points",
                        lambda _collection, requests: [SimpleNamespace(points=[])])
    with pytest.raises(RuntimeError, match="mismatched query batch"):
        fusion.search_fused(lab.engine, lab.client, profile, 1, "周转箱怎么用？", [1., 0., 0.])
