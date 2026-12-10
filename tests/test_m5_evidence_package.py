"""M5-01 evidence packaging regressions on qualified, published M2 artifacts."""

from copy import deepcopy
from hashlib import sha256
import importlib
import json

import pytest

from app.m3_index_maintenance import disable_document
from test_document_index_task import lab
from test_m3_index_lifecycle import isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical
from test_m4_parent_child import F02, F04, adapter, prepare, search


@pytest.fixture
def evidence(adapter):
    return importlib.import_module("app.m5_evidence_package")


@pytest.fixture
def f02(adapter, integration, monkeypatch):
    profile, _, status = prepare(integration, adapter, F02)
    assert status == "PUBLISHED"

    def retrieve(question, **options):
        return search(integration, adapter, profile, monkeypatch, question, **options)

    return profile, retrieve


def package(evidence, lab, profile, result, question, **options):
    return evidence.prepare_evidence_package(lab.engine, lab.directory, profile, 1, result,
                                            question=question, **options)


def test_f02_binds_exact_cells_and_leaves_parent_without_citation(evidence, integration, f02):
    profile, retrieve = f02
    question = "MAT-206 的采购数量是多少？"
    result = retrieve(question)
    found = package(evidence, integration, profile, result, question)
    item, = found.items
    assert item.source.point_id == result["children"][0]["point_id"]
    assert item.source.chunk_id == result["children"][0]["chunk_id"]
    assert item.source_locator.precision == "exact" and item.pdf_pages == (2,)
    assert [(part.row_start, part.row_end) for part in item.source_slices] == [(7, 8)]
    assert [cell.raw_value for cell in item.table_row.cells] == ["6", "LAB-F-006", "MAT-206", "14"]
    assert all(cell.source_locator.precision == "exact" for cell in item.table_row.cells)
    assert item.table_row.header_status == "identified"
    assert "Quantity: 14" in item.model_text and "MAT-202" not in item.model_text
    assert "MAT-202" in found.model_payload()["background"][0]
    assert found.visible_sources == (item.source,)
    assert found.citable_ids == (item.evidence_id,)
    assert found.model_payload()["evidence"] == [{"source_id": item.evidence_id, "text": item.model_text}]
    wire = json.dumps(found.model_payload(), ensure_ascii=False).encode("utf-8")
    assert (found.payload_bytes, found.payload_sha256) == (len(wire), sha256(wire).hexdigest())
    restored = evidence.EvidencePackage.model_validate_json(found.model_dump_json())
    assert restored == found and restored.model_payload() == found.model_payload()


def test_structural_child_is_first_and_deduplicated_with_its_rrf_rank(evidence, integration, f02):
    profile, retrieve = f02
    question = "续页最后一笔批准购买了几件？"
    result = retrieve(question, limit=10)
    structural, = result["structural_evidence"]
    found = package(evidence, integration, profile, result, question)
    item = found.items[0]
    point = structural["point_id"]
    assert item.source.point_id == point
    assert [entry.source.point_id for entry in found.items].count(point) == 1
    assert item.retrieval_rank == [hit["point_id"] for hit in result["children"]].index(point) + 1
    assert item.retrieval_channels[0] == "structural"
    assert item.table_row.row_index == 7


def test_exact_budget_and_one_byte_less_never_create_orphan_ids(evidence, integration, f02):
    profile, retrieve = f02
    question = 'MAT-206 原文含 "引号"、反斜杠 \\ 和换行\n时的预算'
    result = retrieve("MAT-206")
    full = package(evidence, integration, profile, result, question, max_background_bytes=0)
    size = full.payload_bytes
    fit = package(evidence, integration, profile, result, question, max_payload_bytes=size)
    too_small = package(evidence, integration, profile, result, question, max_payload_bytes=size - 1)
    assert len(fit.items) == 1 and not fit.background and fit.payload_bytes == size
    assert fit.items[0].model_text == full.items[0].model_text
    assert fit.citable_ids != full.citable_ids
    assert too_small.citable_ids == too_small.visible_sources == ()
    assert too_small.model_payload() == {"question": question, "evidence": []}
    assert dict(too_small.omissions) == {"evidence_budget": 1}


def test_capped_item_ids_are_the_full_set_sent_to_the_model(evidence, integration, f02):
    profile, retrieve = f02
    question = "MAT-202 和 MAT-206 各是多少？"
    result = retrieve(question)
    found = package(evidence, integration, profile, result, question, max_items=1)
    assert len(found.items) == 1 and dict(found.omissions)["item_limit"] == 1
    assert [item["source_id"] for item in found.model_payload()["evidence"]] == list(found.citable_ids)
    assert all(source.point_id == found.items[0].source.point_id for source in found.visible_sources)


def test_f04_preserves_unknown_header_and_original_merged_cell_coordinates(evidence, adapter, integration, monkeypatch):
    profile, _, status = prepare(integration, adapter, F04)
    assert status == "PUBLISHED"
    question = "Inspection Findings"
    result = search(integration, adapter, profile, monkeypatch, question, limit=10)
    found = package(evidence, integration, profile, result, question)
    table = [item for item in found.items if item.table_row is not None]
    assert table and all(item.pdf_pages == () for item in table)
    assert all(item.table_row.header_status == "unknown" and not item.source_slices[0].header_rows for item in table)
    merged = [cell for item in table for cell in item.table_row.cells if cell.row_span > 1]
    assert merged and all(cell.source_locator.spans[0].kind == "docx" for cell in merged)


def test_tampered_parent_and_out_of_scope_hits_cannot_enter_payload(evidence, integration, f02):
    profile, retrieve = f02
    result = retrieve("MAT-206")
    changed = deepcopy(result)
    changed["parent_contexts"][0]["blocks"][0]["text"] = "INJECTED_OUTSIDE_ARTIFACT"
    found = package(evidence, integration, profile, changed, "MAT-206")
    assert found.citable_ids and not found.background
    assert dict(found.omissions)["background_mismatch"] == 1
    assert "INJECTED_OUTSIDE_ARTIFACT" not in json.dumps(found.model_payload())

    forged = deepcopy(result)
    forged["children"][0]["source_locator"]["spans"][0]["page_number"] = 1
    for data, options in ((forged, {}), (result, {"version_ids": {777}})):
        denied = package(evidence, integration, profile, data, "MAT-206", **options)
        assert denied.visible_sources == denied.citable_ids == denied.background == ()


def test_tampered_artifact_has_no_citable_source(evidence, integration, f02):
    profile, retrieve = f02
    result = retrieve("MAT-206")
    integration.file.write_text("{}", encoding="utf-8")
    found = package(evidence, integration, profile, result, "MAT-206")
    assert not found.items and not found.background
    assert dict(found.omissions) == {"source_unavailable": 1}


def test_revocation_during_read_removes_evidence_and_background(evidence, integration, f02, monkeypatch):
    profile, retrieve = f02
    result = retrieve("MAT-206")
    load = evidence._load_source

    def revoke_after_read(*args):
        loaded = load(*args)
        assert disable_document(integration.engine, 1, 1)
        return loaded

    monkeypatch.setattr(evidence, "_load_source", revoke_after_read)
    found = package(evidence, integration, profile, result, "MAT-206")
    assert found.citable_ids == found.visible_sources == found.background == ()
    assert dict(found.omissions) == {"source_changed": 1}
