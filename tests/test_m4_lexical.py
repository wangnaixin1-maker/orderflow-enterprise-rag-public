"""Regression cases for complete identifier coverage and evidence verification."""

from dataclasses import replace
from functools import partial
import importlib
import json
from types import SimpleNamespace

import pytest
from qdrant_client import models
from sqlalchemy.orm import Session

from app.m3_index_dispatch import complete_parse_result, handoff_candidate
from app.m3_index_lifecycle import _digest, poll_dispatches
from app.m3_index_maintenance import disable_document
from app.m3_index_models import IndexManifest
from test_document_index_task import lab
from test_m3_index_lifecycle import PROFILE, isolated
from test_m3_index_publication import integration


@pytest.fixture
def lexical(monkeypatch):
    monkeypatch.setenv("ORDERFLOW_DB_PASSWORD", "isolated-import-fixture")
    return importlib.import_module("app.m4_lexical")


def parsed(*paragraphs):
    return {"document_version_id": 11, "segments": [
        {"text": text, "paragraph_number": number, "page_number": None}
        for number, text in enumerate(paragraphs, 1)
    ]}


def test_complete_identifier_boundaries_and_normalization(lexical):
    assert lexical.identifier_terms("查一下kit-a-010的颜色，ＫＩＴ－Ａ－０１０的颜色") == ("KIT-A-010",)
    assert lexical.identifier_terms("LAB-A / LAB-AB / SKU-2026-001 / MAT-206") == (
        "LAB-A", "LAB-AB", "SKU-2026-001", "MAT-206",
    )
    assert lexical.identifier_terms("X-KIT-A-010 KIT-A-010_copy KIT-A-0100 KIT-A-0010 KIT-A-010-EXT") == (
        "KIT-A-0100", "KIT-A-0010", "KIT-A-010-EXT",
    )
    assert lexical.identifier_terms("KIT-A-010‑0") == ("KIT-A-010-0",)


def test_cutting_a_long_identifier_cannot_create_a_shorter_match(lexical):
    profile = replace(PROFILE, chunk_size=len("KIT-A-010"), overlap=0)
    cut = lexical.lexical_chunks(parsed("KIT-A-0100"), profile)
    assert [entry["text"] for entry in cut] == ["KIT-A-010", "0"]
    assert all(not entry["identifiers"] for entry in cut)

    overlap = replace(profile, chunk_size=len("KIT-A-0100"), overlap=2)
    chunks = lexical.lexical_chunks(parsed("KIT-A-0100 后缀"), overlap)
    assert chunks[0]["identifiers"] == ["KIT-A-0100"]
    assert all("KIT-A-010" not in entry["identifiers"] for entry in chunks)


@pytest.fixture
def published(integration, lexical):
    lab = integration
    profile = replace(PROFILE, chunker_version=lexical.CHUNKER_VERSION, chunk_size=80)
    document = parsed("退货套件 KIT-A-010 使用蓝色周转箱。", "退货套件 KIT-A-0100 使用黄色周转箱。")
    lab.file.write_text(json.dumps(document), encoding="utf-8")
    candidate = complete_parse_result(lab.engine, lab.directory, 11, 21, lab.file.name, profile)
    poll_dispatches(lab.engine, lambda _: None)
    process = partial(lexical.process_lexical_candidate, lab.engine, lab.client,
                      lambda config, texts: [[1.0, 0.0, 0.0] for _ in texts])
    assert handoff_candidate(lab.engine, lab.directory, candidate.request_id, candidate.version_id,
                             candidate.run_id, process=process) == "PUBLISHED"
    points, _ = lab.client.scroll(profile.collection_name)
    assert len(points) == 2
    with Session(lab.engine) as session:
        record = session.get(IndexManifest, candidate.run_id)
        assert record.verified_at is not None
        assert record.manifest["points"] == {str(point.id): _digest(point.payload) for point in points}
    return lab, profile, points


def controlled_retrieval(published, lexical, monkeypatch, question, mutate=None):
    lab, profile, points = published
    hits = [models.ScoredPoint(id=point.id, version=0, score=1.0, payload=point.payload) for point in points]
    filters = []

    def batch(_collection, requests):
        filters.extend(request.filter for request in requests)
        if mutate is not None:
            mutate(lab, hits)
        # Deliberately ignore Qdrant's filters. The app must independently
        # reject similar identifiers and recheck the currently published scope.
        return [SimpleNamespace(points=hits) for _ in requests]

    monkeypatch.setattr(lab.client, "query_batch_points", batch)
    result = lexical.search_lexical_hybrid(lab.engine, lab.client, profile, 1, question, [1., 0., 0.])
    return result, filters


def test_query_filters_and_groups_exact_ids_before_rrf(published, lexical, monkeypatch):
    result, filters = controlled_retrieval(published, lexical, monkeypatch,
                                           "KIT-A-0100、KIT-A-010 和 KIT-A-011 分别是什么颜色？")
    assert len(filters) == 6
    assert [[item.match.value for item in scope.must if item.key == "identifiers"] for scope in filters] == [
        ["KIT-A-0100"], ["KIT-A-0100"], ["KIT-A-010"], ["KIT-A-010"], ["KIT-A-011"], ["KIT-A-011"],
    ]
    assert all(len(scope.should) == 1 for scope in filters)
    assert "黄色" in result["by_identifier"]["KIT-A-0100"][0]["text"]
    assert "蓝色" in result["by_identifier"]["KIT-A-010"][0]["text"]
    assert result["missing_identifiers"] == ["KIT-A-011"]


def test_corrupted_identifier_payload_cannot_pass_manifest(published, lexical, monkeypatch):
    def mutate(_lab, hits):
        for hit in hits:
            hit.payload["identifiers"] = ["KIT-A-099"]

    result, _ = controlled_retrieval(published, lexical, monkeypatch, "KIT-A-099 什么颜色？", mutate)
    assert result["rrf"] == [] and result["missing_identifiers"] == ["KIT-A-099"]


def test_disable_during_query_rejects_current_hits(published, lexical, monkeypatch):
    def mutate(lab, _hits):
        assert disable_document(lab.engine, 1, 1)

    result, _ = controlled_retrieval(published, lexical, monkeypatch, "KIT-A-010 什么颜色？", mutate)
    assert result["rrf"] == [] and result["missing_identifiers"] == ["KIT-A-010"]
