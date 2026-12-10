"""Bind a generated draft to the exact model input and current published evidence."""

import re
from typing import Literal

from pydantic import ValidationError

from app.ai_client import request_document_answer
from app.chat_routing import DocumentAnswer
from app.m4_fusion import _snapshot
from app.m4_lexical import WIDTH, _identifier_spans, identifier_terms
from app.m4_parent_child import AMBIGUOUS_ROW, CONTINUATION_LAST, _profile_supported
from app.m5_evidence_package import EvidenceItem, EvidencePackage, PackageModel, _load_source, _units, _wire
from app.purchase_order_quantities import explicit_quantities, integer_text
from app.retrieval_repository import build_index_point_id


EVIDENCE_ID = re.compile(r"E-[0-9a-fA-F]{32}-[0-9]+")
QUANTITY_QUERY = re.compile(r"^\s*(?:的\s*)?(?:采购)?数量\s*(?:是|为)?\s*(?:多少|几件)\s*[?。]?\s*$")
CONTINUATION_QUANTITY = re.compile(r"\s*(?:(?:批准)?购买了?|的?(?:采购)?数量\s*(?:是|为)?)?"
                                   r"\s*(?:多少(?:件)?|几件)\s*[?。]?\s*")
COUNT = r"(?:[+-]?[0-9]+|[零一二两三四五六七八九十百千]+)"
QUANTITY_LABEL = re.compile(rf"(?:采购数量|数量|批准购买)\s*(?:是|为|了)?\s*({COUNT})(?![0-9]|\.[0-9])")
BARE_QUANTITY = re.compile(rf"\s*({COUNT})\s*(?:件|个|单位)?[。.!]?\s*")
QUANTITY_HEADERS = {"quantity", "数量", "采购数量"}
INSUFFICIENT_MESSAGE = "当前可用资料不足，无法回答这个问题。"


class CitationValidationError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ValidatedAnswer(PackageModel):
    answer_status: Literal["ANSWERED", "INSUFFICIENT", "CONFLICT"]
    answer: str
    citations: tuple[EvidenceItem, ...]


def _check_package(package):
    if not isinstance(package, EvidencePackage) or not re.fullmatch(r"[0-9a-f]{32}", package.request_id):
        raise CitationValidationError("INVALID_EVIDENCE_PACKAGE")
    expected = tuple(f"E-{package.request_id}-{index}" for index in range(1, len(package.items) + 1))
    item_sources = {item.source for item in package.items}
    if (package.citable_ids != expected or len(item_sources) != len(package.visible_sources)
            or any(entry.source not in item_sources for entry in package.background)):
        raise CitationValidationError("INVALID_EVIDENCE_PACKAGE")


def _check_current(engine, profile, user_id, package, version_ids):
    visible = package.visible_sources
    if not visible:
        return
    scope = _snapshot(engine, user_id, profile, version_ids)
    for source in visible:
        if source.point_id != build_index_point_id(source.index_run_id, source.chunk_id):
            raise CitationValidationError("INVALID_SOURCE_POSITION")
        points = scope.get((source.document_version_id, source.index_run_id), {})
        if points.get(source.point_id) != source.payload_sha256:
            raise CitationValidationError("SOURCE_CHANGED")


def _load_artifacts(engine, root, user_id, package):
    loaded = {}
    for source in package.visible_sources:
        if source.index_run_id in loaded:
            continue
        request = {"user_id": user_id, "document_id": source.document_id,
                   "document_version_id": source.document_version_id, "index_run_id": source.index_run_id,
                   "parent_artifact_sha256": source.artifact_sha256}
        loaded[source.index_run_id] = (source, _load_source(engine, root, request))
    return loaded


def _verify_positions(package, loaded):
    tables = {}
    for item in package.items:
        source = item.source
        witness, (children, parents, blocks, version_number, _) = loaded[source.index_run_id]
        parent = parents.get(source.parent_id)
        child = children.get(source.chunk_id)
        if (parent is None or child is None or source.chunk_id not in parent.child_chunk_ids
                or source.version_number != version_number
                or (source.document_id, source.document_version_id, source.artifact_sha256)
                != (witness.document_id, witness.document_version_id, witness.artifact_sha256)):
            raise CitationValidationError("INVALID_SOURCE_POSITION")
        expected = (item.exact_text, item.model_text, item.source_locator, item.source_slices, item.table_row)
        if (item.section_path != tuple(child.section_path)
                or not any(unit == expected for unit in _units(child, blocks, tables.setdefault(source.index_run_id, {})))):
            raise CitationValidationError("INVALID_SOURCE_POSITION")
    for entry in package.background:
        _, (_, parents, _, _, _) = loaded[entry.source.index_run_id]
        if entry.text != parents[entry.source.parent_id].context_text:
            raise CitationValidationError("INVALID_SOURCE_POSITION")


def _check_references(package, raw_reply):
    try:
        reply = DocumentAnswer.model_validate_json(raw_reply)
    except (ValidationError, TypeError):
        raise CitationValidationError("INVALID_MODEL_REPLY") from None
    ids = reply.source_ids
    if (not reply.answer.strip() or len(ids) != len(set(ids))
            or (reply.answer_status == "INSUFFICIENT") != (not ids)):
        raise CitationValidationError("INVALID_MODEL_REPLY")
    offered = {item.evidence_id: item for item in package.items}
    if not set(ids) <= offered.keys() or not set(EVIDENCE_ID.findall(reply.answer)) <= set(ids):
        raise CitationValidationError("CITATION_NOT_IN_CONTEXT")
    return reply, tuple(offered[key] for key in ids)


def _table_targets(package, citations):
    question = package.question.translate(WIDTH)
    terms = _identifier_spans(question)
    continuation = CONTINUATION_LAST.search(question)
    if continuation and not AMBIGUOUS_ROW.search(question) and not terms:
        targets = {item.evidence_id for item in package.items
                   if item.table_row is not None and "structural" in item.retrieval_channels}
        return targets, CONTINUATION_QUANTITY.fullmatch(question[continuation.end():]) is not None
    if len(terms) != 1 or not QUANTITY_QUERY.fullmatch(question[terms[0][1]:]):
        return None, False
    code = terms[0][2]
    targets = {item.evidence_id for item in package.items if item.table_row is not None
               and code in _row_identifiers(item)}
    if not targets and all(item.table_row is None for item in citations):
        return None, False
    return targets, True


def _row_identifiers(item):
    return {code for cell in item.table_row.cells for code in identifier_terms(cell.display_text)}


def _cell_quantity(item, blocks):
    part, = item.source_slices
    if item.table_row.header_status != "identified":
        return None
    columns = {cell.column_index for cell in blocks[part.block_id].data.cells
               if cell.row_index in part.header_rows and cell.col_span == 1
               and cell.display_text.strip().casefold() in QUANTITY_HEADERS}
    if len(columns) != 1:
        return None
    values = [integer_text(cell.raw_value.strip()) for cell in item.table_row.cells
              if cell.column_index in columns and cell.col_span == 1 and cell.raw_value and cell.raw_value.strip()]
    return values[0] if len(values) == 1 else None


def _check_table_citations(package, reply, citations, loaded):
    if reply.answer_status != "ANSWERED":
        return
    targets, check_quantity = _table_targets(package, citations)
    if targets is None:
        return
    if any(item.evidence_id not in targets for item in citations):
        raise CitationValidationError("CITATION_ROW_MISMATCH")
    text = EVIDENCE_ID.sub("", reply.answer.translate(WIDTH))
    if not set(identifier_terms(text)) <= set.union(*[_row_identifiers(item) for item in citations]):
        raise CitationValidationError("CITATION_ROW_MISMATCH")
    if not check_quantity:
        return
    expected = {_cell_quantity(item, loaded[item.source.index_run_id][1][2]) for item in citations}
    if None in expected:
        raise CitationValidationError("TABLE_QUANTITY_UNVERIFIED")
    tagged = {integer_text(value) for value in QUANTITY_LABEL.findall(text)}
    bare = BARE_QUANTITY.fullmatch(text)
    amounts = explicit_quantities(text) | tagged
    if bare:
        amounts.add(integer_text(bare.group(1)))
    if (re.search(r"不是|并非|不等于|不少于|不超过|至少|至多|大约|约为|没有", text)
            or len(expected) != 1 or amounts != expected):
        raise CitationValidationError("CITATION_VALUE_MISMATCH")


def validate_citations(engine, root, profile, user_id, package, *, submitted_message, raw_reply,
                       version_ids=None) -> ValidatedAnswer:
    """Validate a draft with the exact user message recorded by the trusted sender."""
    if not _profile_supported(profile) or type(user_id) is not int or user_id <= 0:
        raise ValueError("invalid citation validation scope")
    _check_package(package)
    if submitted_message != _wire(package.model_payload()).decode("utf-8"):
        raise CitationValidationError("MODEL_CONTEXT_MISMATCH")
    _check_current(engine, profile, user_id, package, version_ids)
    try:
        loaded = _load_artifacts(engine, root, user_id, package)
    except (OSError, ValueError, KeyError, TypeError):
        _check_current(engine, profile, user_id, package, version_ids)
        raise CitationValidationError("SOURCE_UNAVAILABLE") from None
    _verify_positions(package, loaded)
    reply, citations = _check_references(package, raw_reply)
    _check_table_citations(package, reply, citations, loaded)
    _check_current(engine, profile, user_id, package, version_ids)
    answer = INSUFFICIENT_MESSAGE if reply.answer_status == "INSUFFICIENT" else reply.answer.strip()
    return ValidatedAnswer(answer_status=reply.answer_status, answer=answer, citations=citations)


def generate_validated_answer(engine, root, profile, user_id, package, *, version_ids=None,
                              timeout_seconds=30.0, generate=request_document_answer) -> ValidatedAnswer:
    """Run the current model client and validate before returning any generated text."""
    if not _profile_supported(profile) or type(user_id) is not int or user_id <= 0:
        raise ValueError("invalid citation validation scope")
    # Take an independent request-local copy before an external model call.
    _check_package(package)
    sealed = EvidencePackage.model_validate_json(package.model_dump_json())
    _check_current(engine, profile, user_id, sealed, version_ids)
    if not sealed.items:
        return ValidatedAnswer(answer_status="INSUFFICIENT", answer=INSUFFICIENT_MESSAGE, citations=())
    payload = sealed.model_payload()
    submitted = _wire(payload).decode("utf-8")
    raw = generate(payload, timeout_seconds=timeout_seconds)
    if _wire(payload).decode("utf-8") != submitted:
        raise CitationValidationError("MODEL_CONTEXT_MISMATCH")
    return validate_citations(engine, root, profile, user_id, sealed, submitted_message=submitted,
                              raw_reply=raw, version_ids=version_ids)
