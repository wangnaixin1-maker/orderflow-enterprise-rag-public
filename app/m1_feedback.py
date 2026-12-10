"""Authenticated, append-only intake of M1 feedback reports."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai_models import AIMessage, AIRun
from app.m1_access import ConversationScope, not_found, organization_for
from app.m1_answer import PROTOCOL, _conversation
from app.m1_feedback_models import FeedbackReport, FeedbackTraceLink


FeedbackType = Literal["ANSWER_INCORRECT", "ANSWER_INCOMPLETE", "CITATION_INVALID", "RETRIEVAL_MISS",
                       "ROUTE_ERROR", "TOOL_ERROR", "OTHER"]
LinkStatus = Literal["LINKED", "TRACE_UNVERIFIED", "REQUEST_UNVERIFIED"]


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback_type: FeedbackType
    description: str = Field(min_length=1, max_length=2000)
    source: Literal["BUSINESS", "MANUAL_TEST"] = "BUSINESS"
    conversation_id: int | None = Field(default=None, gt=0, strict=True)
    request_id: UUID | None = None
    trace_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    eval_run_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    case_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,128}$")

    @model_validator(mode="after")
    def validate_submission(self):
        if not self.description.strip():
            raise ValueError("description must contain text")
        if (self.conversation_id is None) != (self.request_id is None):
            raise ValueError("conversation_id and request_id must be supplied together")
        if self.source != "MANUAL_TEST" and (self.eval_run_id is not None or self.case_id is not None):
            raise ValueError("evaluation references require a manual test submission")
        return self


class Receipt(BaseModel):
    feedback_id: str
    review_status: Literal["NEW"] = "NEW"
    link_status: LinkStatus
    duplicate_of_id: str | None
    created_at: datetime


class FeedbackRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def redact_validation_error(request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse({"detail": "INVALID_FEEDBACK"}, status_code=422,
                                    headers={"Cache-Control": "no-store"})

        return redact_validation_error


def _authorize_submission(session, user_id, organization_id, conversation_id):
    if conversation_id is None:
        organization_for(session, user_id, organization_id, lock=True)
        return
    # Match the answer publication lock order (conversation, then organization).
    org = _conversation(session, user_id, conversation_id, lock=True)
    if org.id != organization_id or session.get(ConversationScope, conversation_id) is None:
        raise not_found()


def _answer_for(session, organization_id, conversation_id, request_id):
    if request_id is None:
        return None
    run = session.scalar(select(AIRun).where(AIRun.conversation_id == conversation_id,
                                             AIRun.request_key == request_id, AIRun.status == "SUCCESS"))
    if run is None or run.assistant_message_id is None:
        return None
    answer = session.get(AIMessage, run.assistant_message_id)
    if answer is None or answer.conversation_id != conversation_id or answer.role != "assistant":
        return None
    context = answer.chat_context
    if not isinstance(context, dict) or (context.get("protocol"), context.get("organization_id")) != (PROTOCOL, organization_id):
        return None
    return run


def _collect(session, user_id, organization_id, data):
    _authorize_submission(session, user_id, organization_id, data.conversation_id)
    request_id = str(data.request_id) if data.request_id is not None else None
    run = _answer_for(session, organization_id, data.conversation_id, request_id)
    trace = session.get(FeedbackTraceLink, run.id) if run is not None else None
    trace_id = trace.trace_id if trace is not None and data.trace_id in (None, trace.trace_id) else None
    link_status = "REQUEST_UNVERIFIED" if run is None else "TRACE_UNVERIFIED"
    if trace_id is not None:
        link_status = "LINKED"

    duplicate_key = sha256(json.dumps([
        data.source, data.feedback_type, data.conversation_id, request_id,
        data.trace_id if request_id is None else None, data.eval_run_id, data.case_id,
        " ".join(data.description.split()),
    ], ensure_ascii=False).encode("utf-8")).hexdigest()
    # Organization row remains locked through insertion, including concurrent repeats.
    duplicate_of = session.scalar(select(FeedbackReport.feedback_id).where(
        FeedbackReport.organization_id == organization_id, FeedbackReport.reporter_user_id == user_id,
        FeedbackReport.duplicate_key == duplicate_key, FeedbackReport.duplicate_of_id.is_(None)))
    created_at = datetime.now(timezone.utc)
    record = FeedbackReport(
        feedback_id=uuid4().hex, organization_id=organization_id, reporter_user_id=user_id,
        source=data.source, feedback_type=data.feedback_type, description=data.description,
        conversation_id=data.conversation_id, request_id=request_id, linked_run_id=run.id if run is not None else None,
        answer_message_id=run.assistant_message_id if run is not None else None, reported_trace_id=data.trace_id,
        trace_id=trace_id, eval_run_id=data.eval_run_id, case_id=data.case_id, link_status=link_status,
        duplicate_key=duplicate_key, duplicate_of_id=duplicate_of, created_at=created_at.replace(tzinfo=None),
    )
    session.add(record)
    return Receipt(feedback_id=record.feedback_id, link_status=link_status, duplicate_of_id=duplicate_of,
                   created_at=created_at)


def build_feedback_router(engine, authenticate):
    router = APIRouter(route_class=FeedbackRoute)

    @router.post("/m1/organizations/{organization_id}/feedback", status_code=201, response_model=Receipt)
    def submit(organization_id: int, data: Submission, response: Response, user_id: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session, session.begin():
            return _collect(session, user_id, organization_id, data)

    return router
