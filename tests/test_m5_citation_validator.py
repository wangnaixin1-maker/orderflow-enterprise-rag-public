"""Check model-visible IDs, authoritative positions and post-generation eligibility."""

import importlib
import json

import pytest
from sqlalchemy.orm import Session

from app.document_models import DocumentVersion
from app.m3_index_maintenance import disable_document
from test_document_index_task import lab
from test_m3_index_lifecycle import isolated
from test_m3_index_publication import integration
from test_m4_lexical import lexical
from test_m4_parent_child import adapter
from test_m5_evidence_package import evidence, f02, package


EXACT = "MAT-206 的采购数量是多少？"
LAST = "续页最后一笔批准购买了几件？"


@pytest.fixture
def validator(evidence):
    return importlib.import_module("app.m5_citation_validator")


@pytest.fixture
def qualified(evidence, integration, f02):
    profile, retrieve = f02

    def make(question=EXACT, **kwargs):
        return package(evidence, integration, profile, retrieve(question, limit=10), question, **kwargs)

    return profile, make


def response(text, *source_ids, status="ANSWERED"):
    return json.dumps({"answer_status": status, "answer": text, "source_ids": list(source_ids)}, ensure_ascii=False)


def validate(validator, lab, profile, offered, draft, *, submitted=None, **options):
    if submitted is None:
        submitted = json.dumps(offered.model_payload(), ensure_ascii=False)
    return validator.validate_citations(lab.engine, lab.directory, profile, 1, offered, submitted_message=submitted,
                                        raw_reply=draft, **options)


@pytest.mark.parametrize("text", ["MAT-206 的采购数量是 14。", "LAB-F-006 的数量为十四件。", "14"])
def test_returned_citation_is_the_original_row_and_cells(validator, integration, qualified, text):
    profile, make = qualified
    offered = make()
    approved = validate(validator, integration, profile, offered, response(text, *offered.citable_ids))
    citation, = approved.citations
    assert approved.answer_status == "ANSWERED" and approved.answer == text
    assert citation.pdf_pages == (2,) and citation.table_row.row_index == 7
    assert [cell.raw_value for cell in citation.table_row.cells] == ["6", "LAB-F-006", "MAT-206", "14"]
    assert all(cell.source_locator.precision == "exact" for cell in citation.table_row.cells)


@pytest.mark.parametrize("fault,code", [
    ("unknown", "CITATION_NOT_IN_CONTEXT"),
    ("prior_request", "CITATION_NOT_IN_CONTEXT"),
    ("trimmed", "CITATION_NOT_IN_CONTEXT"),
    ("inline", "CITATION_NOT_IN_CONTEXT"),
    ("duplicate", "INVALID_MODEL_REPLY"),
    ("empty", "INVALID_MODEL_REPLY"),
    ("wrong_count", "CITATION_VALUE_MISMATCH"),
    ("negated", "CITATION_VALUE_MISMATCH"),
    ("wrong_identifier", "CITATION_ROW_MISMATCH"),
    ("wrong_row", "CITATION_ROW_MISMATCH"),
])
def test_invalid_reply_never_returns_a_draft(validator, integration, qualified, fault, code):
    profile, make = qualified
    offered = make(LAST if fault in {"wrong_row", "trimmed"} else EXACT, max_items=1 if fault == "trimmed" else 12)
    cited = offered.citable_ids[0]
    text = "采购数量是 14 件。"
    if fault == "unknown":
        cited = "UNKNOWN"
    elif fault == "prior_request":
        cited = make().citable_ids[0]
    elif fault == "trimmed":
        assert dict(offered.omissions)["item_limit"] > 0
        cited = f"E-{offered.request_id}-2"
    elif fault == "inline":
        text += f"见E-{offered.request_id}-99"
    elif fault == "wrong_count":
        text = "采购数量是 41 件。"
    elif fault == "negated":
        text = "采购数量不是 14 件。"
    elif fault == "wrong_identifier":
        text = "MAT-202 的采购数量是 14 件。"
    elif fault == "wrong_row":
        other = next(item for item in offered.items if item.table_row and item.table_row.row_index == 2)
        cited = other.evidence_id
        text = "续页最后一笔批准购买了 14 件。"
    draft = "" if fault == "empty" else response(text, cited, *([cited] if fault == "duplicate" else []))
    with pytest.raises(validator.CitationValidationError) as error:
        validate(validator, integration, profile, offered, draft)
    assert error.value.code == code and str(error.value) == code


def test_mutated_model_context_is_rejected(validator, integration, qualified):
    profile, make = qualified
    offered = make()
    wire = offered.model_payload()
    wire["evidence"][0]["text"] = "MAT-206 Quantity: 41"
    draft = response("采购数量是 14 件。", *offered.citable_ids)
    with pytest.raises(validator.CitationValidationError, match="MODEL_CONTEXT_MISMATCH"):
        validate(validator, integration, profile, offered, draft, submitted=json.dumps(wire, ensure_ascii=False))


def test_continuation_lookup_of_non_quantity_keeps_the_row_constraint(validator, integration, qualified):
    profile, make = qualified
    offered = make("续页最后一笔的物料编码是什么？")
    target, = [item for item in offered.items if "structural" in item.retrieval_channels]
    other = next(item for item in offered.items if item.table_row and item.table_row.row_index == 2)
    text = "物料编码是 MAT-206。"
    valid = validate(validator, integration, profile, offered, response(text, target.evidence_id))
    assert valid.answer == text and valid.citations == (target,)
    with pytest.raises(validator.CitationValidationError, match="CITATION_ROW_MISMATCH"):
        validate(validator, integration, profile, offered, response(text, other.evidence_id))


def test_authoritative_row_locator_is_verified_even_if_not_in_model_message(validator, integration, qualified):
    profile, make = qualified
    offered = make()
    forged = offered.model_copy(deep=True)
    forged.items[0].table_row.cells[-1].source_locator.spans[0].page_number = 1
    assert forged.payload_sha256 == offered.payload_sha256
    with pytest.raises(validator.CitationValidationError, match="INVALID_SOURCE_POSITION"):
        validate(validator, integration, profile, forged, response("数量是 14。", *forged.citable_ids))


def test_source_artifact_trust_is_rechecked_after_model(validator, integration, qualified):
    profile, make = qualified
    offered = make()
    integration.file.write_text("{}", encoding="utf-8")
    with pytest.raises(validator.CitationValidationError, match="SOURCE_UNAVAILABLE"):
        validate(validator, integration, profile, offered, response("数量是 14。", *offered.citable_ids))


def test_post_model_lookup_rejects_scope_change_even_on_insufficient(validator, integration, qualified):
    profile, make = qualified
    offered = make()

    def generate(payload, **kwargs):
        assert payload["background"]
        assert disable_document(integration.engine, 1, 1)
        return response("依据不足。", status="INSUFFICIENT")

    with pytest.raises(validator.CitationValidationError, match="SOURCE_CHANGED"):
        validator.generate_validated_answer(integration.engine, integration.directory, profile, 1, offered,
                                            generate=generate)


def test_new_version_arriving_during_position_validation_blocks_old_answer(validator, integration, qualified,
                                                                              monkeypatch):
    profile, make = qualified
    offered = make()
    load_source = validator._load_source

    def commit_new_version(*args):
        loaded = load_source(*args)
        with Session(integration.engine) as session, session.begin():
            previous = session.get(DocumentVersion, 11)
            session.add(DocumentVersion(id=30, document_id=1, version_number=2, original_filename=previous.original_filename,
                                        storage_path=previous.storage_path, file_size=previous.file_size,
                                        sha256=previous.sha256, parse_status="PENDING"))
        return loaded

    monkeypatch.setattr(validator, "_load_source", commit_new_version)
    with pytest.raises(validator.CitationValidationError, match="SOURCE_CHANGED"):
        validate(validator, integration, profile, offered, response("数量是 14。", *offered.citable_ids))


def test_insufficient_has_a_server_message_and_empty_packages_skip_generation(validator, integration, qualified):
    profile, make = qualified
    offered = make()
    safe = validate(validator, integration, profile, offered,
                    response("不确定，但数值肯定为 41。", status="INSUFFICIENT"))
    assert safe.answer_status == "INSUFFICIENT" and "41" not in safe.answer and not safe.citations
    empty = make(version_ids={777})

    def unexpected_call(*args, **kwargs):
        pytest.fail("empty evidence must skip generation")

    skipped = validator.generate_validated_answer(integration.engine, integration.directory, profile, 1, empty,
                                                   generate=unexpected_call)
    assert safe == skipped
