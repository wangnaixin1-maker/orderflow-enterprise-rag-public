"""Organization-scoped feedback review with transactional, append-only events."""

from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.m1_access import not_found, require_organization_admin
from app.m1_feedback import FeedbackRoute, FeedbackType
from app.m1_feedback_context import read_review_context
from app.m1_feedback_models import FeedbackReport, FeedbackReviewEvent


ReviewStatus = Literal["NEW", "UNDER_REVIEW", "NEEDS_INFO", "ACCEPTED", "REJECTED", "DUPLICATE"]
Decision = Literal["UNDER_REVIEW", "NEEDS_INFO", "ACCEPTED", "REJECTED", "DUPLICATE"]
FeedbackId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
RouteFeedbackId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
EvidenceId = Annotated[str, Field(max_length=128, pattern=r"^E-[a-f0-9]{32}-[1-9][0-9]*$")]

TRANSITIONS = {
    ("NEW", "UNDER_REVIEW"): "REVIEW_STARTED",
    ("NEEDS_INFO", "UNDER_REVIEW"): "REVIEW_RESUMED",
    ("UNDER_REVIEW", "NEEDS_INFO"): "INFORMATION_REQUESTED",
    ("UNDER_REVIEW", "ACCEPTED"): "FEEDBACK_ACCEPTED",
    ("UNDER_REVIEW", "REJECTED"): "FEEDBACK_REJECTED",
    ("UNDER_REVIEW", "DUPLICATE"): "DUPLICATE_CONFIRMED",
}


class ReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    new_status: Decision
    expected_version: int = Field(ge=0, strict=True)
    review_reason: str = Field(min_length=1, max_length=2000)
    classification: FeedbackType
    evidence_references: list[EvidenceId] = Field(default_factory=list, max_length=12)
    duplicate_of_feedback_id: FeedbackId | None = None

    @model_validator(mode="after")
    def validate_review(self):
        if (self.new_status == "DUPLICATE") != (self.duplicate_of_feedback_id is not None):
            raise ValueError("a duplicate target is required exclusively for DUPLICATE")
        if len(set(self.evidence_references)) != len(self.evidence_references):
            raise ValueError("evidence references must be unique")
        return self


def _record(session, org_id, feedback_id, *, lock=False):
    query = select(FeedbackReport).where(FeedbackReport.organization_id == org_id,
                                         FeedbackReport.feedback_id == feedback_id)
    record = session.scalar(query.with_for_update() if lock else query)
    if record is None:
        raise not_found()
    return record


def _history_query(record):
    return select(FeedbackReviewEvent).where(FeedbackReviewEvent.feedback_id == record.feedback_id,
                                             FeedbackReviewEvent.organization_id == record.organization_id)


def _version(session, record):
    return session.scalar(_history_query(record).with_only_columns(func.max(FeedbackReviewEvent.version))) or 0


def _utc(value):
    return value.replace(tzinfo=timezone.utc).isoformat()


def _summary(row, version):
    return {"feedback_id": row.feedback_id, "organization_id": row.organization_id,
            "feedback_type": row.feedback_type, "source": row.source, "created_at": _utc(row.created_at),
            "review_status": row.review_status, "review_version": version, "link_status": row.link_status,
            "suggested_duplicate_of_id": row.duplicate_of_id}


def _review_summary(row, latest):
    return {**_summary(row, latest.version if latest is not None else 0),
            "review_status": latest.new_status if latest is not None else "NEW",
            "confirmed_duplicate_of_id": latest.duplicate_of_feedback_id if latest is not None else None}


def _event(row):
    return {"audit_event_id": row.audit_event_id, "feedback_id": row.feedback_id, "organization_id": row.organization_id,
            "version": row.version, "event_type": row.event_type, "previous_status": row.previous_status,
            "new_status": row.new_status, "reviewer_id": row.reviewer_id, "review_reason": row.review_reason,
            "classification": row.classification, "evidence_references": row.evidence_references,
            "duplicate_of_feedback_id": row.duplicate_of_feedback_id, "request_id": row.request_id,
            "created_at": _utc(row.created_at)}


def _check_duplicate(session, record, target_id):
    if target_id is None:
        return
    target = _record(session, record.organization_id, target_id)
    where_used = select(FeedbackReviewEvent.audit_event_id).where(
        FeedbackReviewEvent.organization_id == record.organization_id,
        FeedbackReviewEvent.duplicate_of_feedback_id == record.feedback_id,
    ).limit(1)
    if (target.feedback_id == record.feedback_id or target.review_status == "DUPLICATE"
            or session.scalar(where_used) is not None):
        raise HTTPException(409, "INVALID_DUPLICATE_TARGET")


def _check_evidence(context, command):
    request = context["request"]
    if request["status"] not in ("CURRENT", "NO_EVIDENCE"):
        raise HTTPException(409, "REVIEW_CONTEXT_UNAVAILABLE")
    allowed = {item["evidence_id"] for item in request["citations"]}
    package = context["evidence_package"]["value"]
    if package is not None:
        allowed.update(item["evidence_id"] for item in package["items"])
    if not set(command.evidence_references) <= allowed:
        raise HTTPException(409, "REVIEW_EVIDENCE_NOT_CURRENT")


def _transition(session, root, profile, org_id, user_id, feedback_id, command):
    require_organization_admin(session, user_id, org_id, lock=True)
    record = _record(session, org_id, feedback_id, lock=True)
    version = _version(session, record)
    if command.expected_version != version:
        raise HTTPException(409, "REVIEW_VERSION_CONFLICT")
    previous = record.review_status
    event_type = TRANSITIONS.get((previous, command.new_status))
    if event_type is None:
        raise HTTPException(409, "INVALID_REVIEW_TRANSITION")
    _check_duplicate(session, record, command.duplicate_of_feedback_id)
    if command.new_status == "ACCEPTED" or command.evidence_references:
        _check_evidence(read_review_context(session, root, profile, org_id, user_id, record), command)
    event = FeedbackReviewEvent(
        feedback_id=record.feedback_id, organization_id=org_id, version=version + 1, event_type=event_type,
        previous_status=previous, new_status=command.new_status, reviewer_id=user_id,
        review_reason=command.review_reason, classification=command.classification,
        evidence_references=command.evidence_references, duplicate_of_feedback_id=command.duplicate_of_feedback_id,
        request_id=record.request_id, created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    record.review_status = command.new_status
    session.add(event)
    session.flush()
    return _event(event)


def build_feedback_review_router(engine, root, profile, authenticate):
    router = APIRouter(route_class=FeedbackRoute)
    path = "/m1/organizations/{org_id}/feedback"

    @router.get(path)
    def queue(org_id: int, response: Response, status: ReviewStatus | None = None,
              offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
              user_id: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        latest = (select(func.max(FeedbackReviewEvent.version))
                  .where(FeedbackReviewEvent.feedback_id == FeedbackReport.feedback_id).scalar_subquery())
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
            query = select(FeedbackReport, latest).where(FeedbackReport.organization_id == org_id)
            if status is not None:
                query = query.where(FeedbackReport.review_status == status)
            rows = session.execute(query.order_by(FeedbackReport.created_at.desc(), FeedbackReport.feedback_id)
                                   .offset(offset).limit(limit + 1)).all()
            return {"items": [_summary(row, version or 0) for row, version in rows[:limit]],
                    "next_offset": offset + limit if len(rows) > limit else None}

    @router.get(path + "/{feedback_id}")
    def detail(org_id: int, feedback_id: RouteFeedbackId, response: Response, user_id: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
            row = _record(session, org_id, feedback_id)
            latest = session.scalar(_history_query(row).order_by(FeedbackReviewEvent.version.desc()).limit(1))
            return {**_review_summary(row, latest), "reporter_user_id": row.reporter_user_id,
                    "description": row.description, "conversation_id": row.conversation_id, "request_id": row.request_id,
                    "answer_message_id": row.answer_message_id, "reported_trace_id": row.reported_trace_id,
                    "eval_run_id": row.eval_run_id, "case_id": row.case_id,
                    "context": read_review_context(session, root, profile, org_id, user_id, row)}

    @router.get(path + "/{feedback_id}/history")
    def history(org_id: int, feedback_id: RouteFeedbackId, response: Response, user_id: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            require_organization_admin(session, user_id, org_id)
            row = _record(session, org_id, feedback_id)
            events = session.scalars(_history_query(row).order_by(FeedbackReviewEvent.version)).all()
            return {**_review_summary(row, events[-1] if events else None), "description": row.description,
                    "request_id": row.request_id, "events": [_event(event) for event in events]}

    @router.post(path + "/{feedback_id}/review", status_code=201)
    def review(org_id: int, feedback_id: RouteFeedbackId, data: ReviewCommand, response: Response,
               user_id: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        try:
            with Session(engine) as session, session.begin():
                return _transition(session, root, profile, org_id, user_id, feedback_id, data)
        except SQLAlchemyError:
            raise HTTPException(503, "REVIEW_NOT_SAVED") from None

    return router
