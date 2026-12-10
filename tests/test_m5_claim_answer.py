"""Regressions for supported claims, incomplete answers and conflicting evidence."""

import importlib
import json

import pytest
from sqlalchemy.orm import Session

from app.document_models import Document, DocumentProcessingRun, DocumentVersion
from app.m3_index_dispatch import complete_parse_result
from app.m3_index_lifecycle import poll_dispatches
from test_document_index_task import lab
from test_m3_index_lifecycle import isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical
from test_m4_parent_child import ROOT, adapter, search
from test_m5_citation_validator import qualified, validator
from test_m5_evidence_package import evidence, f02, package


PARTIAL = "MAT-206 的采购数量和预计到货日期分别是什么？"
CONFLICT = "榕梓试验仓区的标签记录需要保存多少天？"


@pytest.fixture
def engine(validator):
    return importlib.import_module("app.m5_claim_answer")


def generate(draft=()):
    return lambda *_args, **_options: json.dumps({"claims": list(draft)}, ensure_ascii=False)


def answer(engine, lab, profile, offered, draft=()):
    return engine.generate_claim_answer(lab.engine, lab.directory, profile, 1, offered, generate=generate(draft))


def publish_text(lab, adapter, profile, name, payload, index):
    from app.chunking import chunk_document
    from app.parent_child import build_parent_child
    from app.parser_adapter import ExistingParserAdapter

    source = lab.directory / name
    source.write_text(payload, encoding="utf-8")
    canonical = ExistingParserAdapter().parse(source, document_id=f"claim-test-{index}", document_version_id="v1")
    children = chunk_document(canonical, "heading-aware")
    batch = build_parent_child(canonical, children, section_level=2)
    with Session(lab.engine) as session, session.begin():
        session.add(Document(id=index, user_id=1, title=name, purpose="KNOWLEDGE"))
        session.flush()
        session.add(DocumentVersion(id=index, document_id=index, version_number=1,
                                    original_filename=name, storage_path=name, file_size=source.stat().st_size,
                                    sha256=canonical.document_ref.content_hash[7:], parse_status="RUNNING"))
        session.flush()
        session.add(DocumentProcessingRun(id=index, document_version_id=index, status="RUNNING"))
    envelope = adapter.ParentChildArtifact(protocol=adapter.PROTOCOL, document_id=index, document_version_id=index,
                                           canonical=canonical, batch=batch)
    filename = f"claim-{index}.json"
    (lab.directory / filename).write_text(envelope.model_dump_json(), encoding="utf-8")
    candidate = complete_parse_result(lab.engine, lab.directory, index, index, filename, profile)
    assert poll_dispatches(lab.engine, lambda _: None) == 1
    assert adapter.handoff_parent_child(lab.engine, lab.directory, candidate, lab.client,
                                        lambda _, texts: [[1., 0., 0.] for _ in texts]) == "PUBLISHED"
    return canonical


def test_partial_answer_discards_unproved_date_and_wrong_number(engine, integration, qualified):
    profile, build = qualified
    offered = build(PARTIAL)
    source_id, = offered.citable_ids
    actual = answer(engine, integration, profile, offered, [
        {"field": "quantity", "value": "41", "evidence_id": source_id},
        {"field": "arrival_date", "value": "2026-12-01", "evidence_id": source_id},
    ])
    assert actual.answer_status == "PARTIAL" and actual.missing_fields == ("arrival_date",)
    claim, = actual.claims
    proof, = claim.evidence
    assert (claim.field, claim.value, proof.row_index, proof.column_index, proof.quote) == ("quantity", "14", 7, 3, "14")
    assert actual.citations[0].pdf_pages == (2,)
    assert actual.rejected_model_claims == 2 and "为 41" not in actual.answer and "2026-12-01" not in actual.answer


def test_both_requested_fields_from_same_row_are_a_complete_answer(engine, evidence, adapter, integration, qualified,
                                                                   monkeypatch):
    profile, _ = qualified
    publish_text(integration, adapter, profile, "expected.csv",
                 "SKU,物料编码,数量,预计到货日期\nLAB-A-001,MAT-801,14,2026-12-01\n"
                 "LAB-B-001,MAT-802,24,2026-12-02\n", 81)
    question = PARTIAL.replace("MAT-206", "MAT-801")
    result = search(integration, adapter, profile, monkeypatch, question, version_ids={81})
    offered = package(evidence, integration, profile, result, question)
    actual = answer(engine, integration, profile, offered)
    assert actual.answer_status == "ANSWERED" and actual.missing_fields == ()
    assert [(claim.field, claim.value) for claim in actual.claims] == [
        ("quantity", "14"), ("arrival_date", "2026-12-01"),
    ]
    assert [(claim.evidence[0].row_index, claim.evidence[0].column_index) for claim in actual.claims] == [(1, 2), (1, 3)]


@pytest.mark.parametrize("peer,expected,values", [
    ("same_scope", "CONFLICTING", {"30", "60"}),
    ("other_scope", "ANSWERED", {"30"}),
    ("different_epoch", "INSUFFICIENT", set()),
    ("excluded_scope", "ANSWERED", {"30"}),
])
def test_retention_conflict_uses_scope_and_explicit_equal_authority(engine, evidence, adapter, integration, qualified,
                                                                      monkeypatch, peer, expected, values):
    profile, _ = qualified
    folder = ROOT / "docs/acceptance_files/rag_l26_l28/corpus"
    first = (folder / "conflict_a.md").read_text(encoding="utf-8")
    second = (folder / "conflict_b.md").read_text(encoding="utf-8")
    if peer == "other_scope":
        second = second.replace("榕梓试验仓区", "杉木试验仓区")
    if peer == "different_epoch":
        second = second.replace("同日生效", "次年生效")
    if peer == "excluded_scope":
        second = second.replace("适用榕梓试验仓区", "不适用榕梓试验仓区")
    sources = {71: publish_text(integration, adapter, profile, "first.md", first, 71),
               72: publish_text(integration, adapter, profile, "other.md", second, 72)}
    result = search(integration, adapter, profile, monkeypatch, CONFLICT, version_ids=set(sources))
    offered = package(evidence, integration, profile, result, CONFLICT)
    advocate = next(item for item in offered.items if item.source.document_id == 71)
    actual = answer(engine, integration, profile, offered, [
        {"field": "retention_days", "value": "30", "evidence_id": advocate.evidence_id},
    ])
    assert actual.answer_status == expected and {claim.value for claim in actual.claims} == values
    mapping = {item.evidence_id: item.source.document_id for item in actual.citations}
    for claim in actual.claims:
        proof, = claim.evidence
        block, = [block for block in sources[mapping[proof.evidence_id]].blocks if block.block_id == proof.block_id]
        assert block.text[proof.start_char:proof.end_char] == proof.quote


def test_cross_request_id_and_changed_model_context_are_rejected(engine, validator, integration, qualified):
    profile, build = qualified
    offered = build(PARTIAL)
    with pytest.raises(validator.CitationValidationError, match="CITATION_NOT_IN_CONTEXT"):
        answer(engine, integration, profile, offered, [
            {"field": "quantity", "value": "14", "evidence_id": build(PARTIAL).citable_ids[0]},
        ])

    def mutate(payload, **_):
        payload["evidence"].clear()
        return '{"claims":[]}'

    with pytest.raises(validator.CitationValidationError, match="MODEL_CONTEXT_MISMATCH"):
        engine.generate_claim_answer(integration.engine, integration.directory, profile, 1, offered, generate=mutate)


def test_full_user_request_is_required_for_supported_table_questions(engine, integration, qualified):
    profile, build = qualified
    offered = build("MAT-206 的采购数量是多少？然后查询订单。")

    def unexpected(*_, **_kwargs):
        pytest.fail("unsupported compound request must not reach the claim generator")

    actual = engine.generate_claim_answer(integration.engine, integration.directory, profile, 1, offered,
                                          generate=unexpected)
    assert actual.answer_status == "INSUFFICIENT" and not actual.claims and not actual.citations


def test_excerpt_requires_a_complete_literal_sentence_with_the_requested_topic(
        engine, evidence, adapter, integration, qualified, monkeypatch):
    profile, _ = qualified
    original = "入库须在到货当天登记。每周盘点一次。"
    publish_text(integration, adapter, profile, "excerpt.md", original, 74)
    question = "请引用关于入库的原文"
    result = search(integration, adapter, profile, monkeypatch, question, version_ids={74})
    offered = package(evidence, integration, profile, result, question)
    source_id, = offered.citable_ids
    good = answer(engine, integration, profile, offered, [
        {"field": "excerpt", "value": "入库须在到货当天登记。", "evidence_id": source_id},
    ])
    assert good.answer_status == "ANSWERED" and good.claims[0].evidence[0].start_char == 0
    for unsupported in ("入库须在到货当天登记", "每周盘点一次。"):
        bad = answer(engine, integration, profile, offered, [
            {"field": "excerpt", "value": unsupported, "evidence_id": source_id},
        ])
        assert bad.answer_status == "INSUFFICIENT" and not bad.claims and not bad.citations
