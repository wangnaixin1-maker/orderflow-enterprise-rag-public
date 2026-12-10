"""Isolated, authenticated HTTP entry points for verified M5 answers."""

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai_models import AIConversation, AIMessage, AIRun
from app.chat_routing import explicit_stock_sku
from app.chunk_schemas import TextSlice
from app.document_models import Document, DocumentVersion
from app.m4_chat_plan import plan_routes
from app.m4_final_retrieval import search_final
from app.m4_fusion import _snapshot
from app.m5_citation_validator import CitationValidationError, _check_current, _load_artifacts, _verify_positions
from app.m5_claim_answer import TextProof, generate_claim_answer
from app.m5_evidence_package import EvidenceSource, prepare_evidence_package
from app.mcp_client import call_mcp_tool_sync
from app.models import User


LOGGER = logging.getLogger(__name__)
PROTOCOL = "orderflow-m5-qa-v1"


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=2000)
    document_id: int | None = Field(default=None, gt=0, strict=True)
    request_key: UUID = Field(default_factory=uuid4)


@dataclass(frozen=True)
class PendingAnswer:
    result: dict
    sources: tuple[EvidenceSource, ...] = ()


def _result(status, answer, *, claims=(), missing_fields=(), citations=(), tools=()):
    return {"answer_status": status, "answer": answer, "claims": list(claims),
            "missing_fields": list(missing_fields), "citations": list(citations), "tools": list(tools)}


def _citation(item):
    source = item.source
    return {"evidence_id": item.evidence_id, "document_id": source.document_id,
            "title": source.document_title, "document_version_id": source.document_version_id,
            "version_number": source.version_number, "index_run_id": source.index_run_id,
            "chunk_id": source.chunk_id, "pages": list(item.pdf_pages),
            "location": item.source_locator.model_dump(mode="json")}


def _source_key(source):
    return (source.document_version_id, source.index_run_id, source.point_id, source.payload_sha256)


def _sources_current(snapshot, sources):
    return all(snapshot.get((version, run), {}).get(point) == digest for version, run, point, digest in sources)


def _conversation(session, user_id, conversation_id, *, lock=False):
    record = session.get(AIConversation, conversation_id, with_for_update=lock)
    if record is None or record.user_id != user_id:
        raise HTTPException(404, "CONVERSATION_NOT_FOUND")


def _messages(session, conversation_id):
    return session.scalars(select(AIMessage).where(AIMessage.conversation_id == conversation_id)
                           .order_by(AIMessage.id)).all()


def _prior_result(session, profile, user_id, conversation_id, key, fingerprint):
    run = session.scalar(select(AIRun).where(AIRun.conversation_id == conversation_id, AIRun.request_key == key))
    if run is None:
        return None
    if run.request_fingerprint != fingerprint:
        raise HTTPException(409, "REQUEST_KEY_CONFLICT")
    message = session.get(AIMessage, run.assistant_message_id)
    receipt = message.chat_context
    sources = receipt["sources"]
    if sources and not _sources_current(_snapshot(session.connection(), user_id, profile, None), sources):
        raise HTTPException(409, "SOURCE_CHANGED")
    return receipt["result"]


class VerifiedQA:
    def __init__(self, engine, client, root, profile, embed, *, generate=generate_claim_answer,
                 stock=call_mcp_tool_sync):
        if engine.dialect.name not in {"mysql", "mariadb"}:
            raise ValueError("verified QA requires MySQL document locks")
        self.engine = engine.execution_options(isolation_level="READ COMMITTED")
        self.client = client
        self.root = root
        self.profile = profile
        self.embed = embed
        self.generate = generate
        self.stock = stock

    def _scope(self, user_id, document_id):
        if document_id is None:
            return None
        with Session(self.engine) as session:
            document = session.get(Document, document_id)
            if document is None or document.user_id != user_id or document.purpose != "KNOWLEDGE":
                raise HTTPException(404, "DOCUMENT_NOT_FOUND")
            return set(session.scalars(select(DocumentVersion.id).where(DocumentVersion.document_id == document_id)))

    def _package(self, user_id, query, version_ids):
        routes = search_final(self.engine, self.client, self.root, self.profile, user_id, query, self.embed(query),
                              version_ids=version_ids)
        return prepare_evidence_package(self.engine, self.root, self.profile, user_id, routes,
                                        question=query, version_ids=version_ids)

    def _stock_read(self, user_id, sku):
        data = self.stock("get_product_stock", {"sku": sku}, current_user_id=user_id)
        if (not isinstance(data, dict) or data.get("sku") != sku or type(data.get("found")) is not bool
                or (data["found"] and (type(data.get("is_active")) is not bool
                                       or type(data.get("stock")) is not int or data["stock"] < 0))):
            raise HTTPException(503, "INVALID_STOCK_RESULT")
        available = data["found"] and data["is_active"]
        return {"source": "MCP", "tool": "get_product_stock", "sku": sku,
                "stock": data["stock"] if available else None}

    def _stock_answer(self, user_id, sku, package=None, version_ids=None):
        if package is not None:
            _check_current(self.engine, self.profile, user_id, package, version_ids)
        stock = self._stock_read(user_id, sku)
        count = stock["stock"]
        stock_text = f"{sku} 的当前库存为 {count} 件。" if count is not None else f"当前无法确认 {sku} 的库存。"
        missing = [] if count is not None else ["current_stock"]
        if package is None:
            return PendingAnswer(_result("ANSWERED" if not missing else "INSUFFICIENT", stock_text,
                                         missing_fields=missing, tools=(stock,)))

        # Resolve only explicit minimum-stock statements tied to the exact SKU.
        pattern = re.compile(rf"^{re.escape(sku)}\s*的\s*最低(?:安全)?(?:库存|备货量|备货标准)"
                             r"\s*(?:为|是)\s*([0-9]{1,9})\s*件(?=[，。,.\s]|$)", re.IGNORECASE)
        proofs = {}
        try:
            loaded = _load_artifacts(self.engine, self.root, user_id, package)
        except (ValueError, OSError, KeyError, TypeError):
            _check_current(self.engine, self.profile, user_id, package, version_ids)
            raise
        _verify_positions(package, loaded)
        for item in package.items:
            _, (_, _, blocks, _, _) = loaded[item.source.index_run_id]
            for part in item.source_slices:
                if not isinstance(part, TextSlice):
                    continue
                match = pattern.match(blocks[part.block_id].text)
                if match is None or part.start_char > match.start() or match.end() > part.end_char:
                    continue
                proof = TextProof(evidence_id=item.evidence_id, block_id=part.block_id,
                                  start_char=match.start(), end_char=match.end(), quote=match[0])
                proofs.setdefault(int(match[1]), (proof, item))

        claims = [{"field": "minimum_stock", "value": str(value), "evidence": [proof.model_dump(mode="json")]}
                  for value, (proof, _) in sorted(proofs.items())]
        citations = tuple(_citation(item) for item in {pair[1].evidence_id: pair[1] for pair in proofs.values()}.values())
        if len(proofs) > 1:
            status, note = "CONFLICTING", "资料列出了不同的最低库存，无法确定对比标准。"
        elif not proofs:
            missing.append("minimum_stock")
            status = "INSUFFICIENT" if count is None else "PARTIAL"
            note = "资料未提供可核验的最低库存。"
        else:
            minimum, = proofs
            note = f"资料规定的最低库存为 {minimum} 件。"
            status = "PARTIAL" if count is None else "ANSWERED"
            if count is not None:
                note += "当前库存低于最低标准。" if count < minimum else "当前库存已达到最低标准。"
        return PendingAnswer(_result(status, stock_text + note, claims=claims, missing_fields=missing,
                                     citations=citations, tools=(stock,)), package.visible_sources)

    def _prepare(self, user_id, payload, history):
        plans = plan_routes(payload.question, history, document_id=payload.document_id)
        primary = plans[0]
        if primary.mode == "CLARIFY":
            return PendingAnswer(_result("INSUFFICIENT", primary.message))
        version_ids = self._scope(user_id, primary.document_id)
        sku = explicit_stock_sku(primary)
        if sku:
            package = self._package(user_id, plans[1].query, version_ids) if len(plans) == 2 else None
            return self._stock_answer(user_id, sku, package, version_ids)
        query = primary.query
        package = self._package(user_id, query, version_ids)
        answer = self.generate(self.engine, self.root, self.profile, user_id, package, version_ids=version_ids)
        return PendingAnswer(_result(answer.answer_status, answer.answer,
                                     claims=(claim.model_dump(mode="json") for claim in answer.claims),
                                     missing_fields=answer.missing_fields,
                                     citations=(_citation(item) for item in answer.citations)), package.visible_sources)

    def answer(self, user_id, conversation_id, payload):
        key = str(payload.request_key)
        fingerprint = sha256(json.dumps([payload.question, payload.document_id]).encode("utf-8")).hexdigest()
        with Session(self.engine) as session:
            _conversation(session, user_id, conversation_id)
            previous = _prior_result(session, self.profile, user_id, conversation_id, key, fingerprint)
            if previous is not None:
                return previous
            history = tuple({"role": "user", "content": message.content}
                            for message in _messages(session, conversation_id) if message.role == "user")
        try:
            prepared = self._prepare(user_id, payload, history)
        except CitationValidationError as exc:
            if exc.code == "SOURCE_CHANGED":
                raise HTTPException(409, "SOURCE_CHANGED") from None
            raise HTTPException(503, "DEPENDENCY_ERROR") from None

        with Session(self.engine) as session, session.begin():
            _conversation(session, user_id, conversation_id, lock=True)
            # Use the same document locks as M3 publication and withdrawal. Hold them through commit.
            for document_id in sorted({source.document_id for source in prepared.sources}):
                session.get(Document, document_id, with_for_update=True)
            previous = _prior_result(session, self.profile, user_id, conversation_id, key, fingerprint)
            if previous is not None:
                return previous
            sources = tuple(_source_key(source) for source in prepared.sources)
            if sources and not _sources_current(_snapshot(session.connection(), user_id, self.profile, None), sources):
                raise HTTPException(409, "SOURCE_CHANGED")
            result = prepared.result
            user = AIMessage(conversation_id=conversation_id, role="user", content=payload.question)
            assistant = AIMessage(conversation_id=conversation_id, role="assistant", content=result["answer"],
                                  chat_context={"protocol": PROTOCOL, "sources": sources, "result": result})
            session.add_all((user, assistant))
            session.flush()
            session.add(AIRun(conversation_id=conversation_id, user_message_id=user.id,
                              assistant_message_id=assistant.id, status="SUCCESS", finished_at=func.now(),
                              request_key=key, request_fingerprint=fingerprint))
        return result

    def history(self, user_id, conversation_id):
        with Session(self.engine) as session:
            _conversation(session, user_id, conversation_id)
            messages = _messages(session, conversation_id)
            snapshot = _snapshot(session.connection(), user_id, self.profile, None)
            result = []
            for message in messages:
                entry = {"id": message.id, "role": message.role}
                receipt = message.chat_context
                if message.role == "user":
                    entry["content"] = message.content
                elif receipt and receipt.get("protocol") == PROTOCOL:
                    if _sources_current(snapshot, receipt["sources"]):
                        entry.update(content=message.content, result=receipt["result"])
                    else:
                        entry["status"] = "SOURCE_CHANGED"
                else:
                    continue
                result.append(entry)
            return result


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def build_qa_app(qa, auth_secret):
    """Build the isolated API without mounting it in the production application."""
    app = FastAPI()
    bearer = HTTPBearer(auto_error=False)

    def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        unauthorized = HTTPException(401, "UNAUTHORIZED", headers={"WWW-Authenticate": "Bearer"})
        if credentials is None:
            raise unauthorized
        try:
            token = jwt.decode(credentials.credentials, auth_secret, algorithms=["HS256"],
                               options={"require": ["sub", "exp"]})
            user_id = int(token["sub"])
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise unauthorized from None
        with Session(qa.engine) as session:
            if user_id <= 0 or session.get(User, user_id) is None:
                raise unauthorized
        return user_id

    def run(user_id, conversation_id, payload):
        try:
            return qa.answer(user_id, conversation_id, payload)
        except HTTPException:
            raise
        except Exception as exc:
            LOGGER.warning("M5 QA dependency error type=%s", type(exc).__name__)
            raise HTTPException(503, "DEPENDENCY_ERROR") from None

    @app.post("/m5/conversations", status_code=201)
    def create(user_id: int = Depends(authenticate)):
        with Session(qa.engine) as session, session.begin():
            conversation = AIConversation(user_id=user_id)
            session.add(conversation)
            session.flush()
            result = {"id": conversation.id}
        return result

    @app.post("/m5/conversations/{conversation_id}/answer")
    def answer(conversation_id: int, payload: Question, user_id: int = Depends(authenticate)):
        return run(user_id, conversation_id, payload)

    @app.post("/m5/conversations/{conversation_id}/stream")
    def stream(conversation_id: int, payload: Question, user_id: int = Depends(authenticate)):
        with Session(qa.engine) as session:
            _conversation(session, user_id, conversation_id)

        def events():
            yield _sse("status", {"status": "VERIFYING"})
            try:
                result = run(user_id, conversation_id, payload)
            except HTTPException as exc:
                yield _sse("error", {"code": exc.detail})
                return
            yield _sse("text", {"text": result["answer"]})
            yield _sse("done", result)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/m5/conversations/{conversation_id}/messages")
    def history(conversation_id: int, user_id: int = Depends(authenticate)):
        return qa.history(user_id, conversation_id)

    return app
