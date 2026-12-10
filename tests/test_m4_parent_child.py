"""Publish frozen M2 children and verify that expansion preserves their evidence."""

from dataclasses import replace
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.document_models import DocumentIndexRun, DocumentVersion
from app.m3_index_dispatch import complete_parse_result
from app.m3_index_lifecycle import poll_dispatches
from app.m3_index_maintenance import disable_document
from app.m3_index_models import IndexManifest
from test_document_index_task import lab
from test_m3_index_lifecycle import PROFILE, isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical


ROOT = Path(__file__).resolve().parents[1]
F02 = "F02_continued_table"
F04 = "F04_merged_table"


@pytest.fixture
def adapter(lexical):
    return importlib.import_module("app.m4_parent_child")


def prepare(integration, adapter, name, *, mismatch=False):
    lab = integration
    canonical = json.loads((ROOT / f"exports/m2_03_parser_reacceptance/{name}.canonical.json").read_bytes())
    batch = json.loads((ROOT / f"exports/m2_05_parent_child/{name}.parent-child.json").read_bytes())
    with Session(lab.engine) as session, session.begin():
        version = session.get(DocumentVersion, 11)
        version.sha256 = "0" * 64 if mismatch else canonical["document_ref"]["content_hash"][7:]
    lab.file.write_text(json.dumps({"protocol": adapter.PROTOCOL, "document_id": 1, "document_version_id": 11,
                                    "canonical": canonical, "batch": batch}), encoding="utf-8")
    profile = replace(PROFILE, parser_version=adapter.PROTOCOL, chunker_version=adapter.CHUNKER,
                      chunk_size=480, overlap=48)
    candidate = complete_parse_result(lab.engine, lab.directory, 11, 21, lab.file.name, profile)
    assert poll_dispatches(lab.engine, lambda _: None) == 1
    result = adapter.handoff_parent_child(lab.engine, lab.directory, candidate, lab.client,
                                         lambda profile, texts: [[1., 0., 0.] for _ in texts])
    return profile, candidate, result


def search(lab, adapter, profile, monkeypatch, question, **kwargs):
    points, _ = lab.client.scroll(profile.collection_name, limit=100)
    scored = [SimpleNamespace(id=point.id, payload=point.payload, score=1.0) for point in points]
    # Fake the ranking transport to also exercise defensive application filtering.
    monkeypatch.setattr(lab.client, "query_batch_points",
                        lambda _collection, requests: [SimpleNamespace(points=scored) for _ in requests])
    return adapter.search_parent_child(lab.engine, lab.client, lab.directory, profile, 1, question,
                                       [1., 0., 0.], **kwargs)


def test_only_children_are_indexed_and_parent_expands_once(integration, adapter, monkeypatch):
    lab = integration
    profile, _, status = prepare(lab, adapter, F02)
    assert status == "PUBLISHED"
    assert lab.client.count(profile.collection_name).count == 8
    found = search(lab, adapter, profile, monkeypatch, "MAT-202 和 MAT-206 各是多少？")
    expected, = found["by_identifier"]["MAT-206"]
    assert "Quantity: 14" in expected["text"]
    assert expected["child_page_start"] == expected["child_page_end"] == 2
    assert expected["source_locator"]["precision"] == "exact"
    assert {span["page_number"] for span in expected["source_locator"]["spans"]} == {2}
    assert [(item["row_start"], item["row_end"]) for item in expected["source_slices"]] == [(7, 8)]
    parent, = found["parent_contexts"]
    assert len(parent["matched_child_ids"]) == 2
    table, = [block for block in parent["blocks"] if block["type"] == "table"]
    assert {span["page_number"] for cell in table["data"]["cells"]
            for span in cell["source_locator"]["spans"]} == {1, 2}


def test_budget_omits_entire_parent_with_unchanged_child_evidence(integration, adapter, monkeypatch):
    profile, _, status = prepare(integration, adapter, F02)
    assert status == "PUBLISHED"
    full = search(integration, adapter, profile, monkeypatch, "MAT-206")
    exact_fit = search(integration, adapter, profile, monkeypatch, "MAT-206",
                       parent_budget_bytes=full["parent_context_bytes"])
    assert exact_fit["parent_contexts"] == full["parent_contexts"]
    limited = search(integration, adapter, profile, monkeypatch, "MAT-206",
                     parent_budget_bytes=full["parent_context_bytes"] - 1)
    assert limited["children"] == full["children"]
    assert limited["parent_contexts"] == [] and limited["parent_context_bytes"] == 0
    assert limited["omissions"][0]["reason"] == "context_budget"


def test_tampered_artifact_removes_context_and_keeps_signed_evidence(integration, adapter, monkeypatch):
    profile, _, status = prepare(integration, adapter, F02)
    assert status == "PUBLISHED"
    integration.file.write_text("{}", encoding="utf-8")
    result = search(integration, adapter, profile, monkeypatch, "MAT-206")
    assert result["children"] and not result["parent_contexts"]
    assert result["omissions"][0]["reason"] == "artifact_unavailable"


def test_recheck_after_expansion_rejects_stale_child_and_parent(integration, adapter, monkeypatch):
    profile, _, status = prepare(integration, adapter, F02)
    assert status == "PUBLISHED"
    load = adapter._load_parent_batch

    def disable_after_load(*args):
        parent_batch = load(*args)
        assert disable_document(integration.engine, 1, 1)
        return parent_batch

    monkeypatch.setattr(adapter, "_load_parent_batch", disable_after_load)
    result = search(integration, adapter, profile, monkeypatch, "MAT-206")
    assert result["children"] == result["parent_contexts"] == result["omissions"] == []
    assert result["missing_identifiers"] == ["MAT-206"]


def test_unconfirmed_docx_table_header_is_preserved(integration, adapter, monkeypatch):
    profile, _, status = prepare(integration, adapter, F04)
    assert status == "PUBLISHED"
    result = search(integration, adapter, profile, monkeypatch, "Inspection Findings")
    table, = [block for parent in result["parent_contexts"] for block in parent["blocks"] if block["type"] == "table"]
    assert table["data"]["header_status"] == "unknown"
    assert table["data"]["header_row_indices"] == []
    assert any(cell["row_span"] > 1 for cell in table["data"]["cells"])


def test_sql_source_digest_mismatch_fails_before_manifest(integration, adapter):
    _, candidate, status = prepare(integration, adapter, F02, mismatch=True)
    assert status == "REJECTED"
    with Session(integration.engine) as session:
        assert session.get(IndexManifest, candidate.run_id) is None
        assert session.get(DocumentIndexRun, candidate.run_id).error_message == "PARENT_CHILD_ARTIFACT_INVALID"


def test_continuation_cue_recovers_only_original_published_row(integration, adapter, monkeypatch):
    lab = integration
    profile, _, status = prepare(lab, adapter, F02)
    assert status == "PUBLISHED"
    points, _ = lab.client.scroll(profile.collection_name, limit=100)
    seed = next(point for point in points if "MAT-202" in point.payload["identifiers"])
    raw = SimpleNamespace(id=seed.id, payload=seed.payload, score=1.0)
    monkeypatch.setattr(lab.client, "query_batch_points",
                        lambda _collection, requests: [SimpleNamespace(points=[raw]) for _ in requests])
    def evaluate(question, budget=16 * 1024):
        return adapter.search_parent_child(lab.engine, lab.client, lab.directory, profile, 1, question,
                                           [1., 0., 0.], parent_budget_bytes=budget)
    phrase = "续页最后一笔批准购买了几件？"
    result = evaluate(phrase)
    assert len(result["children"]) == 1 and "MAT-206" not in result["children"][0]["identifiers"]
    structured, = result["structural_evidence"]
    assert structured["identifiers"] == ["LAB-F-006", "MAT-206"]
    assert "Quantity: 14" in structured["text"] and structured["page_number"] == 2
    assert evaluate(phrase, budget=0)["structural_evidence"] == []
    assert evaluate("续页最后一笔还是第一笔？")["structural_evidence"] == []
