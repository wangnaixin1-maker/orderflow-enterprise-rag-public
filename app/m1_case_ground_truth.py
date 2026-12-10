"""Validate the CE-00 PDF quantity/PARTIAL contract against live authorized sources."""

from hashlib import sha256
from io import BytesIO
import json
import re
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.document_models import DocumentVersion
from app.document_paths import stored_path
from app.evals.agent_contract import Case, ExpectedAnswer, Publication, Request, ToolExpectation
from app.evals.agent_metrics import SCORE_VERSION
from app.evals.bindings import verify_original
from app.m1_access import require_document, resolve_search_scope
from app.m1_feedback_context import read_review_context
from app.m1_retrieval import published_scope
from app.m5_claim_answer import QUANTITY_HEADERS, _normalize_value, _requested_fields
from app.parser_adapter import ExistingParserAdapter, MAX_SOURCE_BYTES


RULE = "ce01-pdf-partial-v1"
ABSENCE = "NO_SUPPORT_IN_PINNED_SOURCE"
FROZEN_F02 = "c35cc2dcc22ccb01105665deb4404cdecd112792ff74a6a7db238c178801108b"
ARRIVAL_WORDS = re.compile(
    r"\b(?:arrival|delivery|ETA|shipment|ships?|received)\b|\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b|到货|交货|收货|发货",
    re.IGNORECASE,
)


class CandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=2000)
    request: Request
    route: Literal["RAG", "MCP", "Hybrid"]
    tools: list[ToolExpectation] = Field(default_factory=list, max_length=10)
    answer: ExpectedAnswer
    publication: Publication
    scoring_rule: str = Field(min_length=1, max_length=100)
    document_version_id: int = Field(gt=0, strict=True)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    page: int = Field(gt=0, strict=True)
    printed_row: str = Field(min_length=1, max_length=32)
    row: int = Field(ge=0, strict=True)
    column: int = Field(ge=0, strict=True)
    row_values: list[str] = Field(min_length=1, max_length=30)
    absence_basis: Literal["NO_SUPPORT_IN_PINNED_SOURCE", "EXPLICITLY_ABSENT", "COLLECTION_INCOMPLETE", "SOURCE_STALE"]
    absence_reason: str = Field(min_length=1, max_length=2000)
    corpus_complete: bool = Field(strict=True)
    alternative_source_note: str | None = Field(default=None, min_length=1, max_length=2000)


class QualityError(ValueError):
    def __init__(self, code, status="BLOCKED"):
        super().__init__(code)
        self.status = status


def canonical_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def digest(data):
    return sha256(data).hexdigest()


def _validate_profile(draft):
    claims = draft.answer.claims
    if draft.scoring_rule != RULE:
        raise QualityError("SCORING_RULE_UNSUPPORTED")
    if (draft.route != "RAG" or draft.tools or draft.request.history or draft.request.library_role != "OWNER"
            or draft.publication.model_dump() != {"http_status": 200, "stream_events": ["status", "text", "done"],
                                                   "history_visible": True}):
        raise QualityError("EXECUTION_SHAPE_UNSUPPORTED")
    fields, subject = _requested_fields(draft.question)
    if (not subject or set(fields) != {"quantity", "arrival_date"} or draft.answer.status != "PARTIAL"
            or draft.answer.missing_fields != ["arrival_date"] or len(claims) != 1 or claims[0].field != "quantity"
            or claims[0].evidence != [draft.evidence_key]):
        raise QualityError("CLAIM_OR_PARTIAL_CONTRACT_INVALID")
    if not draft.corpus_complete or draft.absence_basis != ABSENCE:
        raise QualityError("ABSENCE_REQUIRES_COMPLETE_PINNED_SCOPE", "NEEDS_INFO")
    return subject


def _live_source(session, root, profile, org, actor, reporter, draft):
    version = session.get(DocumentVersion, draft.document_version_id)
    if version is None:
        raise QualityError("SOURCE_NOT_AUTHORIZED_OR_UNAVAILABLE")
    try:
        for user in {actor, reporter}:
            require_document(session, org, user, version.document_id)
        scope = resolve_search_scope(session, actor, org.id, document_id=version.document_id)
    except HTTPException as error:
        if error.status_code not in (403, 404):
            raise
        raise QualityError("SOURCE_NOT_AUTHORIZED_OR_UNAVAILABLE") from None
    generations = published_scope(session, profile, scope)
    active = [(run_id, entry) for (version_id, run_id), entry in generations.items() if version_id == version.id]
    if len(active) != 1 or version.sha256 != draft.source_sha256:
        raise QualityError("SOURCE_VERSION_STALE_OR_HASH_MISMATCH")
    if not version.original_filename.lower().endswith(".pdf"):
        raise QualityError("SOURCE_FORMAT_UNSUPPORTED")
    try:
        source = stored_path(root, version.storage_path)
        with source.open("rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES + 1)
    except (OSError, ValueError):
        raise QualityError("ORIGINAL_UNAVAILABLE", "NEEDS_INFO") from None
    if len(data) > MAX_SOURCE_BYTES or digest(data) != draft.source_sha256:
        raise QualityError("ORIGINAL_HASH_MISMATCH")
    run_id, generation = active[0]
    return version, source, data, run_id, generation.knowledge_base_id


def _pdf_proof(version, path, data, anchor, subject, quantity):
    try:
        verify_original(data, anchor)
        pages = [page.extract_text(extraction_mode="layout") or "" for page in PdfReader(BytesIO(data)).pages]
        document = ExistingParserAdapter().parse(path, document_id=str(version.document_id),
                                                   document_version_id=str(version.id))
    except (OSError, ValueError, PyPdfError):
        raise QualityError("PDF_ANCHOR_NOT_VERIFIABLE") from None
    if document.document_ref.content_hash != f"sha256:{anchor.source.sha256}":
        raise QualityError("ORIGINAL_HASH_MISMATCH")
    # The supported scorer looks at column 2 for the material and column 3 for quantity.
    if len(anchor.row_values) != 4 or anchor.row_values[2] != subject or anchor.column != 3:
        raise QualityError("UNSUPPORTED_TABLE_LAYOUT")
    pattern = re.compile(rf"(?<![\w-]){re.escape(subject)}(?![\w-])", re.IGNORECASE)
    if (not all(page.strip() for page in pages)
            or sum(len(pattern.findall(page)) for page in pages) != 1
            or any(ARRIVAL_WORDS.search(page) for page in pages)):
        raise QualityError("ABSENCE_NOT_VERIFIABLE", "NEEDS_INFO")
    matches = []
    for block in document.blocks:
        if block.type != "table":
            continue
        table = block.data
        row = [cell for cell in table.cells if cell.row_index == anchor.row]
        if [cell.display_text for cell in row] != anchor.row_values:
            continue
        headers = {cell.column_index for cell in table.cells if cell.row_index in table.header_row_indices
                   and cell.col_span == 1 and cell.display_text.strip().casefold() in QUANTITY_HEADERS}
        if (table.header_status != "identified" or table.coverage_status != "complete"
                or anchor.row in table.header_row_indices or headers != {anchor.column}):
            continue
        for cell in row:
            if (cell.column_index == anchor.column and cell.col_span == cell.row_span == 1
                    and cell.source_locator and cell.source_locator.spans
                    and all(span.kind == "pdf" and span.page_number == anchor.page for span in cell.source_locator.spans)
                    and cell.display_text == quantity and _normalize_value("quantity", cell.raw_value or "") == quantity):
                matches.append((block.block_id, cell.source_locator.model_dump(mode="json")))
    if len(matches) != 1:
        raise QualityError("CANONICAL_CELL_OR_CLAIM_MISMATCH")
    return matches[0]


def validate_candidate(session, root, profile, org, actor, report, candidate, revision, draft):
    subject = _validate_profile(draft)
    if subject == "MAT-206" and draft.source_sha256 == FROZEN_F02:
        raise QualityError("FROZEN_BASELINE_CASE_ALREADY_EXISTS")
    version, path, raw, run_id, library_id = _live_source(session, root, profile, org, actor, report.reporter_user_id, draft)
    context = read_review_context(session, root, profile, org.id, actor, report)
    original_question = context["request"]["question"]
    if original_question is not None and original_question != draft.question:
        raise QualityError("QUESTION_DIFFERS_FROM_LINKED_REQUEST")
    if (report.trace_id is None or original_question is None) and not draft.alternative_source_note:
        raise QualityError("MISSING_TRACE_OR_REQUEST_NEEDS_ALTERNATIVE_SOURCE", "NEEDS_INFO")
    question_bytes = canonical_bytes({"cases": [{"id": candidate.case_id, "question": draft.question}]})
    question_hash = digest(question_bytes)
    source_ref = {"path": f"ce04/assets/{draft.source_sha256}/source.pdf", "sha256": draft.source_sha256}
    question_ref = {"path": f"ce04/assets/{question_hash}/questions.json", "sha256": question_hash}
    try:
        case = Case.model_validate({
            "case_id": candidate.case_id, "revision": revision, "split": "regression",
            "family": f"feedback-{version.document_id}-{subject.casefold()}", "review_state": "CANDIDATE", "required": False,
            "source_ref": question_ref, "source_case_id": candidate.case_id, "request": draft.request,
            "route": draft.route, "tools": draft.tools,
            "evidence": [{"key": draft.evidence_key, "document": f"pdf-{draft.source_sha256[:16]}", "source": source_ref,
                          "page": draft.page, "printed_row": draft.printed_row, "row": draft.row,
                          "column": draft.column, "row_values": draft.row_values}],
            "answer": draft.answer, "publication": draft.publication, "scoring_rule": draft.scoring_rule,
        })
    except ValidationError:
        raise QualityError("CE00_CONTRACT_INVALID") from None
    block, locator = _pdf_proof(version, path, raw, case.evidence[0], subject, draft.answer.claims[0].value)
    issue_key = digest(canonical_bytes([version.document_id, subject.casefold(), ["arrival_date", "quantity"], draft.route]))
    proof = {"document_id": version.document_id, "version_id": version.id, "version_number": version.version_number,
             "library_id": library_id, "index_run_id": run_id, "source_sha256": draft.source_sha256,
             "block_id": block, "locator": locator, "evidence_key": draft.evidence_key, "trace_id": report.trace_id,
             "original_request_id": report.request_id, "original_answer_message_id": report.answer_message_id,
             "original_request_status": context["request"]["status"],
             "eval_run_id_hint": report.eval_run_id, "trace_status": context["trace"]["status"],
             "alternative_source_note": draft.alternative_source_note, "absence_basis": draft.absence_basis,
             "absence_reason": draft.absence_reason, "score_version": SCORE_VERSION,
             "scoring_rule": draft.scoring_rule, "execution_status": "REQUIRES_RUNNER_BINDING"}
    return case, proof, issue_key, {source_ref["path"]: raw, question_ref["path"]: question_bytes}
