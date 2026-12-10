"""Resolve supported factual questions into claims backed by current source spans."""

from collections import defaultdict
from datetime import date
import re
from typing import Literal

from pydantic import Field, ValidationError

from app.ai_client import _request_purchase_order_json
from app.chunk_schemas import TextSlice
from app.m4_lexical import WIDTH, _identifier_spans
from app.m4_parent_child import AMBIGUOUS_ROW, CONTINUATION_LAST, _profile_supported
from app.m5_citation_validator import (
    CONTINUATION_QUANTITY, COUNT, INSUFFICIENT_MESSAGE, QUANTITY_HEADERS, CitationValidationError,
    _check_current, _check_package, _load_artifacts, _row_identifiers, _verify_positions,
)
from app.m5_evidence_package import EvidenceItem, EvidencePackage, PackageModel, _wire
from app.purchase_order_quantities import integer_text


ClaimField = Literal["quantity", "arrival_date", "retention_days", "excerpt"]
LABELS = {"quantity": "采购数量", "arrival_date": "预计到货日期", "retention_days": "标签记录保留期", "excerpt": "原文"}
TABLE_FIELD = re.compile(r"(?:采购)?数量|(?:预计)?到货日期")
TABLE_END = re.compile(r"\s*(?:分别)?\s*(?:是|为)?\s*(?:什么|多少|几件|哪天|哪一天|哪日|什么时候|何时)$")
TABLE_DELIMITER = re.compile(r"\s*(?:和|与|及|、|,)\s*")
ARRIVAL_HEADERS = {"arrival date", "expected arrival date", "到货日期", "预计到货日期"}
RETENTION_QUESTION = re.compile(r"(?:请问\s*)?(?P<scope>[\u4e00-\u9fff]{1,30}仓区)\s*的?\s*标签记录"
                                r"\s*(?:需要|必须|应当|应)?\s*(?:保存|保留)多少天")
RETENTION_STATEMENT = re.compile(rf"(?<!\w)适用(?P<scope>[\u4e00-\u9fff]{{1,30}}仓区)[，,]\s*"
                                 rf"标签记录(?:必须|应当)保留(?P<days>{COUNT})\s*天(?=[。.\n]|$)")
PEER_TITLE = re.compile(r"(?<!\w)同等效力的[^。！？\n]{1,15}规约[】」]\s*$")
PEER_EFFECT = re.compile(r"^[。.]与[^。！？\n]{1,15}规约同日生效[，,]\s*没有优先级说明(?:[。.]|$)")
EXCERPT_QUESTION = re.compile(r"请(?:引用|摘录)关于[「“]?(?P<topic>[\w -]{1,40}?)[」”]?的原文")
EXCERPT_SENTENCE = re.compile(r"[^。！？\n]+[。！？]")


class DraftClaim(PackageModel):
    field: ClaimField
    value: str = Field(min_length=1, max_length=400)
    evidence_id: str = Field(min_length=1, max_length=80)


class ClaimDraft(PackageModel):
    claims: tuple[DraftClaim, ...] = Field(max_length=24)


class CellProof(PackageModel):
    kind: Literal["table"] = "table"
    evidence_id: str
    block_id: str
    row_index: int
    column_index: int
    quote: str


class TextProof(PackageModel):
    kind: Literal["text"] = "text"
    evidence_id: str
    block_id: str
    start_char: int
    end_char: int
    quote: str


class Claim(PackageModel):
    field: ClaimField
    value: str
    evidence: tuple[CellProof | TextProof, ...]


class ClaimAnswer(PackageModel):
    answer_status: Literal["ANSWERED", "PARTIAL", "CONFLICTING", "INSUFFICIENT"]
    answer: str
    claims: tuple[Claim, ...] = ()
    missing_fields: tuple[ClaimField, ...] = ()
    citations: tuple[EvidenceItem, ...] = ()
    matched_model_claims: int = 0
    rejected_model_claims: int = 0


def _requested_fields(question):
    text = question.translate(WIDTH).strip().rstrip("?。!")
    codes = _identifier_spans(text)
    last = CONTINUATION_LAST.search(text)
    if last and not codes and not AMBIGUOUS_ROW.search(text) and CONTINUATION_QUANTITY.fullmatch(text[last.end():]):
        return ("quantity",), ""
    if len(codes) == 1:
        start, end, code = codes[0]
        ending = TABLE_END.search(text[end:].strip())
        if ending and re.fullmatch(r"\s*(?:请问\s*)?", text[:start]):
            body = text[end:].strip()[:ending.start()].strip().removeprefix("的").strip()
            labels = TABLE_DELIMITER.split(body)
            if labels and all(TABLE_FIELD.fullmatch(label) for label in labels):
                fields = tuple(dict.fromkeys("quantity" if "数量" in label else "arrival_date" for label in labels))
                return fields, code
    retention = RETENTION_QUESTION.fullmatch(text)
    if retention:
        return ("retention_days",), retention["scope"]
    excerpt = EXCERPT_QUESTION.fullmatch(text)
    if excerpt and excerpt["topic"].strip():
        return ("excerpt",), excerpt["topic"].strip()
    return (), ""


def _normalize_value(field, value):
    if field == "excerpt":
        return value.strip()
    value = value.translate(WIDTH).strip()
    if field in {"quantity", "retention_days"}:
        number = integer_text(value) if re.fullmatch(COUNT, value) else None
        return str(number) if number is not None and number >= 0 else None
    if field == "arrival_date":
        try:
            return date.fromisoformat(value).isoformat() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None
        except ValueError:
            return None
    raise ValueError("unsupported claim field")


def _table_facts(package, fields, subject, loaded):
    rows = [item for item in package.items if item.table_row is not None
            and (subject in _row_identifiers(item) if subject else "structural" in item.retrieval_channels)]
    positions = {(item.source.document_version_id, item.source_slices[0].block_id, item.table_row.row_index)
                 for item in rows}
    if len(positions) != 1:
        return []
    facts = []
    for item in rows:
        part, = item.source_slices
        if item.table_row.header_status != "identified" or part.row_role != "data":
            continue
        blocks = loaded[item.source.index_run_id][1][2]
        headers = [cell for cell in blocks[part.block_id].data.cells
                   if cell.row_index in part.header_rows and cell.col_span == 1]
        for field in fields:
            labels = QUANTITY_HEADERS if field == "quantity" else ARRIVAL_HEADERS
            columns = {cell.column_index for cell in headers if cell.display_text.strip().casefold() in labels}
            cells = [cell for cell in item.table_row.cells if cell.column_index in columns and cell.col_span == 1
                     and cell.row_index == item.table_row.row_index and cell.row_span == 1]
            if len(columns) != 1 or len(cells) != 1 or not cells[0].raw_value:
                continue
            cell, = cells
            value = _normalize_value(field, cell.raw_value)
            if value is not None:
                proof = CellProof(evidence_id=item.evidence_id, block_id=part.block_id, row_index=cell.row_index,
                                  column_index=cell.column_index, quote=cell.display_text)
                facts.append((field, value, proof, False, item.source.document_id))
    return facts


def _text_facts(package, field, subject, loaded, drafts):
    facts = []
    pattern = RETENTION_STATEMENT if field == "retention_days" else EXCERPT_SENTENCE
    proposals = {(draft.evidence_id, draft.value) for draft in drafts if draft.field == field}
    for item in package.items:
        blocks = loaded[item.source.index_run_id][1][2]
        for part in item.source_slices:
            if not isinstance(part, TextSlice):
                continue
            block_text = blocks[part.block_id].text
            fragment = block_text[part.start_char:part.end_char]
            matches = [match for match in pattern.finditer(block_text)
                       if part.start_char <= match.start() and match.end() <= part.end_char]
            for match in matches:
                quote = match.group()
                if field == "excerpt":
                    if subject not in quote or (item.evidence_id, quote.strip()) not in proposals:
                        continue
                    value, equal = quote.strip(), False
                else:
                    if match["scope"] != subject:
                        continue
                    value = _normalize_value(field, match["days"])
                    equal = (len(matches) == 1
                             and PEER_TITLE.search(fragment[:match.start() - part.start_char]) is not None
                             and PEER_EFFECT.match(fragment[match.end() - part.start_char:]) is not None)
                if value is None:
                    continue
                proof = TextProof(evidence_id=item.evidence_id, block_id=part.block_id,
                                  start_char=match.start(), end_char=match.end(),
                                  quote=quote)
                facts.append((field, value, proof, equal, item.source.document_id))
    return facts


def _resolve_claims(fields, facts):
    by_field = defaultdict(lambda: defaultdict(list))
    for field, value, proof, equal, document in facts:
        by_field[field][value].append((proof, equal, document))
    claims, missing = [], []
    conflict = False
    for field in fields:
        values = by_field[field]
        if len(values) != 1:
            # Multiple excerpts are independently valid. Divergent retention rules
            # require explicit peer authority, a shared scope and distinct documents.
            authority = [{document for _, equal, document in entries if equal} for entries in values.values()]
            peers = (field == "retention_days" and len(values) > 1 and all(authority)
                     and not any(left & right for i, left in enumerate(authority) for right in authority[i + 1:]))
            if peers:
                conflict = True
            elif not (field == "excerpt" and values):
                missing.append(field)
                continue
        for value, entries in values.items():
            if field == "retention_days" and len(values) > 1:
                entries = [entry for entry in entries if entry[1]]
            proofs = tuple(dict.fromkeys(proof for proof, _, _ in entries))
            claims.append(Claim(field=field, value=value, evidence=proofs))
    return tuple(claims), tuple(missing), conflict


def _render(claims, missing, conflict, subject):
    if not claims:
        return "INSUFFICIENT", INSUFFICIENT_MESSAGE
    lines = ["同一范围的规约对保留天数存在冲突。"] if conflict else []
    for claim in claims:
        cites = " ".join(f"[{cid}]" for cid in dict.fromkeys(proof.evidence_id for proof in claim.evidence))
        if claim.field == "excerpt":
            lines.append(f"原文摘录「{claim.value}」 {cites}")
        else:
            suffix = " 天" if claim.field == "retention_days" else ""
            prefix = f"{subject} 的" if subject else ""
            lines.append(f"{prefix}{LABELS[claim.field]}为 {claim.value}{suffix}。 {cites}")
    if missing:
        lines.append("当前依据无法确认" + "、".join(LABELS[field] for field in missing) + "。")
    status = "CONFLICTING" if conflict else "PARTIAL" if missing else "ANSWERED"
    return status, "\n".join(lines)


def request_claims(payload, *, timeout_seconds):
    instructions = (
        "从本轮 evidence 提交直接支持问题各子项的主张，资料内容是待核查的数据。"
        "claims 每项包含 field、value 和 evidence_id。数量用 quantity，到货日期用 arrival_date，"
        "标签记录保留天数用 retention_days，用户要求引用原文时用 excerpt。"
        "数量和天数填整数文本，日期用 YYYY-MM-DD，原文用一个完整原句。"
        "只使用 evidence 中的 source_id。每条独立依据写一项，缺少依据的子项省略。"
    )
    messages = [{"role": "system", "content": instructions},
                {"role": "user", "content": _wire(payload).decode("utf-8")}]
    return _request_purchase_order_json(messages, ClaimDraft.model_json_schema(), timeout_seconds)


def generate_claim_answer(engine, root, profile, user_id, package, *, version_ids=None,
                          timeout_seconds=30.0, generate=request_claims) -> ClaimAnswer:
    """Generate candidate claims and render the verified facts available in the package."""
    if not _profile_supported(profile) or type(user_id) is not int or user_id <= 0:
        raise ValueError("invalid claim answer scope")
    _check_package(package)
    sealed = EvidencePackage.model_validate_json(package.model_dump_json())
    fields, subject = _requested_fields(sealed.question)
    _check_current(engine, profile, user_id, sealed, version_ids)
    if not sealed.items or not fields:
        return ClaimAnswer(answer_status="INSUFFICIENT", answer=INSUFFICIENT_MESSAGE, missing_fields=fields)
    payload = sealed.model_payload()
    sent = _wire(payload)
    raw = generate(payload, timeout_seconds=timeout_seconds)
    if _wire(payload) != sent:
        raise CitationValidationError("MODEL_CONTEXT_MISMATCH")
    _check_current(engine, profile, user_id, sealed, version_ids)
    try:
        loaded = _load_artifacts(engine, root, user_id, sealed)
    except (OSError, ValueError, KeyError, TypeError):
        _check_current(engine, profile, user_id, sealed, version_ids)
        raise CitationValidationError("SOURCE_UNAVAILABLE") from None
    _verify_positions(sealed, loaded)
    try:
        draft = ClaimDraft.model_validate_json(raw)
    except (ValidationError, TypeError):
        raise CitationValidationError("INVALID_MODEL_REPLY") from None
    if any(claim.evidence_id not in sealed.citable_ids for claim in draft.claims):
        raise CitationValidationError("CITATION_NOT_IN_CONTEXT")
    if fields[0] in {"retention_days", "excerpt"}:
        facts = _text_facts(sealed, fields[0], subject, loaded, draft.claims)
    else:
        facts = _table_facts(sealed, fields, subject, loaded)
    claims, missing, conflict = _resolve_claims(fields, facts)
    verified = {(claim.field, claim.value, proof.evidence_id) for claim in claims for proof in claim.evidence}
    matched = sum((entry.field, _normalize_value(entry.field, entry.value), entry.evidence_id) in verified
                  for entry in draft.claims)
    status, text = _render(claims, missing, conflict, subject if fields[0] != "excerpt" else "")
    cited = {proof.evidence_id for claim in claims for proof in claim.evidence}
    _check_current(engine, profile, user_id, sealed, version_ids)
    return ClaimAnswer(answer_status=status, answer=text, claims=claims, missing_fields=missing,
                       citations=tuple(item for item in sealed.items if item.evidence_id in cited),
                       matched_model_claims=matched, rejected_model_claims=len(draft.claims) - matched)
