"""Validate organization-scoped evidence and publish answers under current access."""

from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai_models import AIConversation, AIMessage, AIRun
from app.chat_routing import ChatPlan, explicit_stock_sku
from app.chunk_schemas import TextSlice
from app.document_models import Document
from app.m1_access import ConversationScope, not_found, organization_for, resolve_search_scope
from app.m1_feedback_models import FeedbackReviewContext, FeedbackTraceLink
from app.m1_observability import active_trace_id, m1_stage, note_reason
from app.m1_retrieval import published_scope, search_evidence
from app.m4_chat_plan import plan_routes
from app.m5_citation_validator import INSUFFICIENT_MESSAGE, CitationValidationError, _check_package, _verify_positions
from app.m5_claim_answer import (ClaimDraft, TextProof, _render, _requested_fields, _resolve_claims, _table_facts,
                                 _text_facts, request_claims)
from app.m5_evidence_package import EvidencePackage, _load_source, _wire
from app.m5_qa import VerifiedQA, _citation, _messages, _result
from app.mcp_client import call_mcp_tool_sync
from app.retrieval_repository import build_index_point_id


PROTOCOL = "orderflow-m1-qa-v1"


@dataclass(frozen=True)
class PreparedAnswer:
    result: dict
    receipts: tuple = ()
    review_snapshot: dict | None = None


def _receipt(source, generation):
    return (generation.organization_id, generation.knowledge_base_id, source.document_id, source.document_version_id,
            source.index_run_id, source.point_id, source.payload_sha256)


def _attested(generations, receipts):
    for organization, library, document, version, run, point, digest in receipts:
        generation = generations.get((version, run))
        if (generation is None or (generation.organization_id, generation.knowledge_base_id, generation.document_id)
                != (organization, library, document) or generation.points.get(point) != digest):
            return False
    return True


def _read_receipts(engine, profile, scope, package):
    try:
        with Session(engine) as session:
            generations = published_scope(session, profile, scope)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        raise CitationValidationError("SOURCE_CHANGED") from None
    receipts = []
    for source in package.visible_sources:
        generation = generations.get((source.document_version_id, source.index_run_id))
        if (generation is None or generation.document_id != source.document_id
                or generation.points.get(source.point_id) != source.payload_sha256
                or source.point_id != build_index_point_id(source.index_run_id, source.chunk_id)):
            raise CitationValidationError("SOURCE_CHANGED")
        receipts.append(_receipt(source, generation))
    return generations, tuple(receipts)


def _load_scoped_sources(engine, root, package, generations):
    loaded = {}
    for source in package.visible_sources:
        if source.index_run_id in loaded:
            continue
        generation = generations[(source.document_version_id, source.index_run_id)]
        hit = {"user_id": generation.uploader_id, "document_id": source.document_id,
               "document_version_id": source.document_version_id, "index_run_id": source.index_run_id,
               "parent_artifact_sha256": source.artifact_sha256}
        loaded[source.index_run_id] = (source, _load_source(engine, root, hit))
    _verify_positions(package, loaded)
    return loaded


def _minimum_stock(loaded, package, sku):
    found = {}
    pattern = re.compile(rf"^{re.escape(sku)}\s*的\s*最低(?:安全)?(?:库存|备货量|备货标准)"
                         r"\s*(?:为|是)\s*([0-9]{1,9})\s*件(?=[，。,\.\s]|$)", re.IGNORECASE)
    for item in package.items:
        blocks = loaded[item.source.index_run_id][1][2]
        for part in item.source_slices:
            if not isinstance(part, TextSlice):
                continue
            match = pattern.match(blocks[part.block_id].text)
            if match and part.start_char <= match.start() and match.end() <= part.end_char:
                proof = TextProof(evidence_id=item.evidence_id, block_id=part.block_id, start_char=match.start(),
                                  end_char=match.end(), quote=match[0])
                found.setdefault(int(match[1]), (proof, item))
    return found


def _conversation(session, user_id, conversation_id, *, lock=False):
    row = session.get(AIConversation, conversation_id, with_for_update=lock)
    if row is None or row.user_id != user_id:
        raise not_found()
    binding = session.get(ConversationScope, conversation_id)
    return organization_for(session, user_id, binding.organization_id if binding else None, lock=lock)[0]


def _legacy_business_only(message):
    context = message.chat_context
    return (not message.knowledge_results and isinstance(context, dict) and context.get("status") == "REPLIED"
            and context.get("route") == "AUTO" and isinstance(context.get("question"), str)
            and explicit_stock_sku(ChatPlan(mode="AUTO", query=context["question"])) is not None)


def _saved_result(session, profile, scope, conversation_id, key, fingerprint):
    previous = session.scalar(select(AIRun).where(AIRun.conversation_id == conversation_id, AIRun.request_key == key))
    if previous is None:
        return None
    if previous.request_fingerprint != fingerprint:
        raise HTTPException(409, "REQUEST_KEY_CONFLICT")
    message = session.get(AIMessage, previous.assistant_message_id)
    data = message.chat_context if message else None
    if (not isinstance(data, dict) or data.get("protocol") != PROTOCOL or data.get("organization_id") != scope.organization_id
            or not _attested(published_scope(session, profile, scope), data["receipts"])):
        raise HTTPException(409, "SOURCE_CHANGED")
    return data["result"]


def _generate_model_claims(payload, *, timeout_seconds):
    with m1_stage("model"):
        return request_claims(payload, timeout_seconds=timeout_seconds)


class ScopedQA:
    def __init__(self, engine, client, root, profile, embed, *, generate=_generate_model_claims,
                 stock=call_mcp_tool_sync, feedback_enabled=False, feedback_review_enabled=False):
        self.engine, self.client, self.root, self.profile = engine, client, root, profile
        self.embed, self.generate, self.stock = embed, generate, stock
        self.feedback_enabled = feedback_enabled
        self.feedback_review_enabled = feedback_review_enabled

    def create(self, user_id, org_id):
        with Session(self.engine) as session, session.begin():
            org, _ = organization_for(session, user_id, org_id, lock=True)
            row = AIConversation(user_id=user_id)
            session.add(row)
            session.flush()
            session.add(ConversationScope(conversation_id=row.id, organization_id=org.id))
            return {"id": row.id, "organization_id": org.id}

    def check_conversation(self, user_id, conversation_id):
        with m1_stage("access"), Session(self.engine) as session:
            _conversation(session, user_id, conversation_id)

    def _claim_answer(self, scope, package):
        with m1_stage("validation"):
            fields, subject = _requested_fields(package.question)
            generations, receipts = _read_receipts(self.engine, self.profile, scope, package)
            if not fields or not package.items:
                note_reason("UNSUPPORTED_QUESTION" if not fields else "NO_EVIDENCE")
                return PreparedAnswer(_result("INSUFFICIENT", INSUFFICIENT_MESSAGE, missing_fields=fields), receipts)
            loaded = _load_scoped_sources(self.engine, self.root, package, generations)
            payload = package.model_payload()
            sent = _wire(payload)
            _read_receipts(self.engine, self.profile, scope, package)
        raw = self.generate(payload, timeout_seconds=30.0)
        with m1_stage("validation"):
            if _wire(payload) != sent:
                raise CitationValidationError("MODEL_CONTEXT_MISMATCH")
            _read_receipts(self.engine, self.profile, scope, package)
            try:
                draft = ClaimDraft.model_validate_json(raw)
            except ValidationError:
                note_reason("INVALID_MODEL_REPLY")
                raise
            if any(claim.evidence_id not in package.citable_ids for claim in draft.claims):
                raise CitationValidationError("CITATION_NOT_IN_CONTEXT")
            if fields[0] in {"retention_days", "excerpt"}:
                facts = _text_facts(package, fields[0], subject, loaded, draft.claims)
            else:
                facts = _table_facts(package, fields, subject, loaded)
            claims, missing, conflict = _resolve_claims(fields, facts)
            status, answer = _render(claims, missing, conflict, subject if fields[0] != "excerpt" else "")
            cited = {proof.evidence_id for claim in claims for proof in claim.evidence}
            return PreparedAnswer(_result(status, answer, missing_fields=missing,
                                          claims=(claim.model_dump(mode="json") for claim in claims),
                                          citations=(_citation(item) for item in package.items if item.evidence_id in cited)), receipts)

    def _stock_answer(self, user_id, sku, scope, package=None):
        with m1_stage("tool"):
            stock = VerifiedQA._stock_read(self, user_id, sku)
        count = stock["stock"]
        text = f"{sku} 的当前库存为 {count} 件。" if count is not None else f"当前无法确认 {sku} 的库存。"
        missing = [] if count is not None else ["current_stock"]
        if package is None:
            return PreparedAnswer(_result("ANSWERED" if not missing else "INSUFFICIENT", text, missing_fields=missing,
                                          tools=[stock]))
        with m1_stage("validation"):
            generations, receipts = _read_receipts(self.engine, self.profile, scope, package)
            found = _minimum_stock(_load_scoped_sources(self.engine, self.root, package, generations), package, sku)
        claims, citations = [], {}
        for minimum, (proof, item) in sorted(found.items()):
            claims.append({"field": "minimum_stock", "value": str(minimum), "evidence": [proof.model_dump(mode="json")]})
            citations[item.evidence_id] = _citation(item)
        if len(found) > 1:
            status, note = "CONFLICTING", "资料列出了不同的最低库存，无法确定对比标准。"
        elif not found:
            missing.append("minimum_stock")
            status, note = ("INSUFFICIENT" if count is None else "PARTIAL"), "资料未提供可核验的最低库存。"
        else:
            minimum, = found
            note = f"资料规定的最低库存为 {minimum} 件。"
            status = "PARTIAL" if count is None else "ANSWERED"
            if count is not None:
                note += "当前库存低于最低标准。" if count < minimum else "当前库存已达到最低标准。"
        return PreparedAnswer(_result(status, text + note, claims=claims, citations=citations.values(),
                                      missing_fields=missing, tools=[stock]), receipts)

    def _prepare(self, user_id, org_id, payload, history):
        routes = plan_routes(payload.question, history, document_id=payload.document_id)
        primary = routes[0]
        with m1_stage("access"), Session(self.engine) as session:
            scope = resolve_search_scope(session, user_id, org_id, knowledge_base_ids=payload.knowledge_base_ids,
                                         document_id=primary.document_id)
        if primary.mode == "CLARIFY":
            note_reason("CLARIFICATION_REQUIRED")
            return PreparedAnswer(_result("INSUFFICIENT", primary.message))
        sku = explicit_stock_sku(primary)
        if sku and len(routes) == 1:
            return self._stock_answer(user_id, sku, scope)
        question = routes[1].query if sku else primary.query
        ranking = [] if self.feedback_review_enabled else None
        review_options = {"review_ranking": ranking} if ranking is not None else {}
        with m1_stage("retrieval"):
            package = search_evidence(self.engine, self.client, self.root, self.profile, scope, question, self.embed,
                                      **review_options)
        with m1_stage("validation"):
            _check_package(package)
            package = EvidencePackage.model_validate_json(package.model_dump_json())
        prepared = self._stock_answer(user_id, sku, scope, package) if sku else self._claim_answer(scope, package)
        if ranking is not None:
            prepared = replace(prepared, review_snapshot={"ranking": ranking,
                                                           "package": package.model_dump(mode="json")})
        return prepared

    def answer(self, user_id, conversation_id, payload):
        selected = None if payload.knowledge_base_ids is None else sorted(set(payload.knowledge_base_ids))
        key = str(payload.request_key)
        fingerprint = sha256(json.dumps([payload.question, payload.document_id, selected]).encode("utf-8")).hexdigest()
        with m1_stage("access"), Session(self.engine) as session:
            org_id = _conversation(session, user_id, conversation_id).id
            scope = resolve_search_scope(session, user_id, org_id)
            cached = _saved_result(session, self.profile, scope, conversation_id, key, fingerprint)
            if cached is not None:
                note_reason("CACHED_RESULT")
                return cached
            history = tuple({"role": "user", "content": message.content} for message in _messages(session, conversation_id)
                            if message.role == "user")
        try:
            prepared = self._prepare(user_id, org_id, payload, history)
        except CitationValidationError as error:
            note_reason(error.code)
            if error.code == "SOURCE_CHANGED":
                raise HTTPException(409, "SOURCE_CHANGED") from None
            raise HTTPException(503, "DEPENDENCY_ERROR") from None

        with m1_stage("commit"), Session(self.engine) as session, session.begin():
            try:
                org = _conversation(session, user_id, conversation_id, lock=True)
                scope = resolve_search_scope(session, user_id, org.id)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
                raise HTTPException(409, "SOURCE_CHANGED") from None
            for document_id in sorted({receipt[2] for receipt in prepared.receipts}):
                session.get(Document, document_id, with_for_update=True)
            cached = _saved_result(session, self.profile, scope, conversation_id, key, fingerprint)
            if cached is not None:
                note_reason("CACHED_RESULT")
                return cached
            if not _attested(published_scope(session, self.profile, scope), prepared.receipts):
                raise HTTPException(409, "SOURCE_CHANGED")
            user = AIMessage(conversation_id=conversation_id, role="user", content=payload.question)
            assistant = AIMessage(conversation_id=conversation_id, role="assistant", content=prepared.result["answer"],
                                  chat_context={"protocol": PROTOCOL, "organization_id": org.id,
                                                "receipts": prepared.receipts, "result": prepared.result})
            session.add_all((user, assistant))
            session.flush()
            run = AIRun(conversation_id=conversation_id, user_message_id=user.id, assistant_message_id=assistant.id,
                        status="SUCCESS", finished_at=func.now(), request_key=key, request_fingerprint=fingerprint)
            session.add(run)
            trace_id = active_trace_id() if self.feedback_enabled else None
            if trace_id is not None or self.feedback_review_enabled:
                session.flush()
            if trace_id is not None:
                session.add(FeedbackTraceLink(run_id=run.id, trace_id=trace_id))
            if self.feedback_review_enabled:
                snapshot = prepared.review_snapshot or {"ranking": None, "package": None}
                session.add(FeedbackReviewContext(run_id=run.id, snapshot=snapshot))
        return prepared.result

    def history(self, user_id, conversation_id):
        with Session(self.engine) as session:
            org = _conversation(session, user_id, conversation_id)
            messages = _messages(session, conversation_id)
            scope = resolve_search_scope(session, user_id, org.id)
            generations = published_scope(session, self.profile, scope)
            result = []
            for message in messages:
                entry = {"id": message.id, "role": message.role}
                data = message.chat_context
                if message.role == "user" or _legacy_business_only(message):
                    entry["content"] = message.content
                elif not isinstance(data, dict) or data.get("protocol") != PROTOCOL:
                    entry["status"] = "SOURCE_UNVERIFIABLE"
                elif data.get("organization_id") != org.id or not _attested(generations, data["receipts"]):
                    entry["status"] = "SOURCE_CHANGED"
                else:
                    entry.update(content=message.content, result=data["result"])
                result.append(entry)
            return result
