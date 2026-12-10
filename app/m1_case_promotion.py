"""Candidate creation, human review, and Golden Dataset publication under M1 ACLs."""

from datetime import datetime, timezone
import json
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.document_models import DocumentVersion
from app.m1_access import not_found, require_document, require_organization_admin
from app.m1_case_ground_truth import CandidateInput, QualityError, validate_candidate
from app.m1_case_promotion_models import CandidateCase, CandidateEvent, CandidateRevision, DatasetVersion
from app.m1_dataset_promotion import publish_dataset, read_dataset_asset, read_dataset_version
from app.m1_feedback import FeedbackRoute
from app.m1_feedback_context import read_review_context
from app.m1_feedback_models import FeedbackReport, FeedbackReviewEvent


FeedbackId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
CaseId = Annotated[str, Path(pattern=r"^CE04-[a-f0-9]{32}$")]
VersionId = Annotated[str, Path(pattern=r"^ce01-\d{4}-\d{2}-\d{2}\.\d{1,6}$")]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_version: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=1, max_length=2000)


class SaveDraft(Command):
    draft: CandidateInput


class Review(Command):
    result: Literal["APPROVED", "REJECTED", "NEEDS_INFO", "DUPLICATE"]
    duplicate_of_case_id: str | None = Field(default=None, pattern=r"^CE04-[a-f0-9]{32}$")

    @model_validator(mode="after")
    def duplicate_target(self):
        if (self.result == "DUPLICATE") != (self.duplicate_of_case_id is not None):
            raise ValueError("a target is required exclusively for DUPLICATE")
        return self


class Promote(Command):
    case_revision: int = Field(ge=1, strict=True)


class PotentialDuplicate(QualityError):
    def __init__(self, case_id):
        super().__init__("POTENTIAL_DUPLICATE_NEEDS_MANUAL_CONFIRMATION")
        self.case_id = case_id


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _report(session, org_id, feedback_id):
    row = session.scalar(select(FeedbackReport).where(FeedbackReport.organization_id == org_id,
                                                       FeedbackReport.feedback_id == feedback_id))
    if row is None:
        raise not_found()
    return row


def _feedback_decision(session, report, status):
    return session.scalar(select(FeedbackReviewEvent).where(
        FeedbackReviewEvent.organization_id == report.organization_id,
        FeedbackReviewEvent.feedback_id == report.feedback_id, FeedbackReviewEvent.new_status == status,
    ).order_by(FeedbackReviewEvent.version.desc()).limit(1))


def _accepted(session, report):
    event = _feedback_decision(session, report, "ACCEPTED") if report.review_status == "ACCEPTED" else None
    if event is None:
        raise HTTPException(409, "FEEDBACK_NOT_ACCEPTED")
    return event


def _candidate(session, org_id, case_id):
    row = session.scalar(select(CandidateCase).where(CandidateCase.organization_id == org_id,
                                                      CandidateCase.case_id == case_id))
    if row is None:
        raise not_found()
    return row


def _by_feedback(session, org_id, feedback_id):
    return session.scalar(select(CandidateCase).where(CandidateCase.organization_id == org_id,
                                                       CandidateCase.source_feedback_id == feedback_id))


def _state(row):
    return {"case_id": row.case_id, "case_revision": row.revision, "status": row.status,
            "event_version": row.event_version, "source_feedback_id": row.source_feedback_id,
            "organization_id": row.organization_id, "created_by": row.created_by}


def _event(session, row, actor, status, reason, evidence=None):
    previous = row.status
    row.event_version += 1
    row.status = status
    event = CandidateEvent(case_id=row.case_id, event_version=row.event_version, revision=row.revision, actor_id=actor,
                           previous_status=previous if row.event_version > 1 else None, status=status, reason=reason,
                           evidence=evidence or {}, created_at=_now())
    session.add(event)
    return event


def _check_version(row, command):
    if row.event_version != command.expected_version:
        raise HTTPException(409, "CASE_VERSION_CONFLICT")


def _create(session, root, profile, org, actor, feedback_id):
    report = _report(session, org.id, feedback_id)
    acceptance = _accepted(session, report)
    existing = _by_feedback(session, org.id, feedback_id)
    if existing is not None:
        return existing, False
    view = read_review_context(session, root, profile, org.id, actor, report)
    linked = view["request"]["question"] is not None and report.trace_id is not None
    row = CandidateCase(case_id=f"CE04-{uuid4().hex}", organization_id=org.id, source_feedback_id=feedback_id,
                        created_by=actor, created_at=_now(), status="DRAFT", revision=0, event_version=0)
    session.add(row)
    session.flush()
    _event(session, row, actor, "DRAFT" if linked else "NEEDS_INFO", "CANDIDATE_CREATED", {
        "feedback_acceptance_event": acceptance.audit_event_id, "request_id": report.request_id,
        "trace_id": report.trace_id, "trace_status": view["trace"]["status"], "eval_run_id_hint": report.eval_run_id,
        "answer_message_id": report.answer_message_id,
    })
    return row, True


def _validate(session, root, profile, org, actor, report, row, draft):
    case, proof, issue_key, assets = validate_candidate(session, root, profile, org, actor, report, row, row.revision, draft)
    if row.issue_key is not None and row.issue_key != issue_key:
        raise QualityError("CANDIDATE_ISSUE_CHANGED")
    conflict = session.scalar(select(CandidateCase.case_id).where(
        CandidateCase.organization_id == org.id, CandidateCase.issue_key == issue_key,
        CandidateCase.case_id != row.case_id,
    ).limit(1))
    if conflict is not None:
        raise PotentialDuplicate(conflict)
    return case, proof, issue_key, assets


def _draft(session, root, profile, org, actor, row, command):
    _check_version(row, command)
    if row.status == "DUPLICATE":
        raise HTTPException(409, "DUPLICATE_CASE_CONFIRMED")
    report = _report(session, org.id, row.source_feedback_id)
    _accepted(session, report)
    row.revision += 1
    try:
        case, proof, issue, _ = _validate(session, root, profile, org, actor, report, row, command.draft)
        assessment = {"case": case.model_dump(mode="json"), "source_proof": proof}
        row.issue_key = issue
        state = "PENDING_REVIEW"
    except QualityError as error:
        assessment = {"quality_issue": str(error)}
        if isinstance(error, PotentialDuplicate):
            assessment["potential_duplicate_case_id"] = error.case_id
        state = error.status
    session.add(CandidateRevision(case_id=row.case_id, revision=row.revision, author_id=actor,
                                  draft=command.draft.model_dump(mode="json"), assessment=assessment))
    _event(session, row, actor, state, command.reason, assessment.get("source_proof"))
    return {**_state(row), "quality_issue": assessment.get("quality_issue")}


def _verified_revision(session, root, profile, org, actor, report, row, revision):
    try:
        draft = CandidateInput.model_validate_json(json.dumps(revision.draft, ensure_ascii=False))
        case, proof, _, assets = _validate(session, root, profile, org, actor, report, row, draft)
    except QualityError as error:
        raise HTTPException(409, str(error)) from None
    if revision.assessment != {"case": case.model_dump(mode="json"), "source_proof": proof}:
        raise HTTPException(409, "CANDIDATE_EVIDENCE_CHANGED")
    return case, proof, assets


def _review(session, root, profile, org, actor, row, command):
    _check_version(row, command)
    expected = "BLOCKED" if command.result == "DUPLICATE" else "PENDING_REVIEW"
    if row.status != expected:
        raise HTTPException(409, "CASE_NOT_PENDING_REVIEW")
    report = _report(session, org.id, row.source_feedback_id)
    first = _accepted(session, report)
    revision = session.get(CandidateRevision, (row.case_id, row.revision))
    if actor in {row.created_by, revision.author_id, first.reviewer_id}:
        raise HTTPException(403, "INDEPENDENT_REVIEWER_REQUIRED")
    evidence = None
    if command.result == "APPROVED":
        _, evidence, _ = _verified_revision(session, root, profile, org, actor, report, row, revision)
    elif command.result == "DUPLICATE":
        target = _candidate(session, org.id, command.duplicate_of_case_id)
        input_data = CandidateInput.model_validate_json(json.dumps(revision.draft, ensure_ascii=False))
        try:
            _, _, issue, _ = validate_candidate(session, root, profile, org, actor, report, row, row.revision, input_data)
        except QualityError as error:
            raise HTTPException(409, str(error)) from None
        if (revision.assessment.get("potential_duplicate_case_id") != target.case_id
                or target.issue_key != issue or target.status not in {"PENDING_REVIEW", "APPROVED", "PROMOTED"}):
            raise HTTPException(409, "DUPLICATE_TARGET_NOT_VALID")
        evidence = {"duplicate_of_case_id": target.case_id}
    _event(session, row, actor, command.result, command.reason, evidence)
    return _state(row)


def _promote(session, root, profile, org, actor, row, command):
    known = session.scalar(select(DatasetVersion).where(DatasetVersion.case_id == row.case_id,
                                                        DatasetVersion.case_revision == command.case_revision))
    if known is not None:
        _, _, metadata = read_dataset_version(session, org, actor, known.version)
        return metadata, False
    _check_version(row, command)
    if row.status != "APPROVED" or row.revision != command.case_revision:
        raise HTTPException(409, "CASE_NOT_APPROVED")
    approval = session.get(CandidateEvent, (row.case_id, row.event_version))
    report = _report(session, org.id, row.source_feedback_id)
    _accepted(session, report)
    revision = session.get(CandidateRevision, (row.case_id, row.revision))
    case, proof, assets = _verified_revision(session, root, profile, org, actor, report, row, revision)
    if approval.status != "APPROVED" or approval.revision != row.revision or approval.evidence != proof:
        raise HTTPException(409, "APPROVAL_PROOF_MISMATCH")
    confirmed = session.scalars(select(FeedbackReviewEvent.feedback_id).where(
        FeedbackReviewEvent.organization_id == org.id, FeedbackReviewEvent.new_status == "DUPLICATE",
        FeedbackReviewEvent.duplicate_of_feedback_id == row.source_feedback_id,
    )).all()
    matched = session.scalars(select(CandidateCase.source_feedback_id).join(CandidateEvent, (
        (CandidateEvent.case_id == CandidateCase.case_id) & (CandidateEvent.event_version == CandidateCase.event_version)
    )).where(CandidateCase.organization_id == org.id, CandidateCase.status == "DUPLICATE",
             CandidateEvent.evidence["duplicate_of_case_id"].as_string() == row.case_id)).all()
    feedback_ids = [row.source_feedback_id, *sorted(set(confirmed) | set(matched))]
    version = publish_dataset(session, org, actor, case, proof, assets, feedback_ids, approval.actor_id,
                              command.reason, _now())
    _event(session, row, actor, "PROMOTED", command.reason,
           {"dataset_version": version.version, "manifest_sha256": version.manifest_sha256})
    return {**version.record, "manifest_sha256": version.manifest_sha256}, True


def _read_draft(session, org, actor, case_id, number):
    revision = session.get(CandidateRevision, (case_id, number))
    if revision is None:
        raise not_found()
    version = session.get(DocumentVersion, revision.draft["document_version_id"])
    if version is None:
        raise not_found()
    require_document(session, org, actor, version.document_id)
    return revision


def build_case_promotion_router(engine, root, profile, authenticate):
    router = APIRouter(route_class=FeedbackRoute)
    base = "/m1/organizations/{org_id}"
    feedback_path = base + "/feedback/{feedback_id}/candidate"
    candidate_path = base + "/case-candidates/{case_id}"
    version_path = base + "/dataset-versions/{version}"

    def mutating(org_id, actor, operation):
        try:
            with Session(engine) as session, session.begin():
                org = require_organization_admin(session, actor, org_id, lock=True)
                return operation(session, org)
        except SQLAlchemyError:
            raise HTTPException(503, "CASE_CHANGE_NOT_SAVED") from None

    @router.post(feedback_path, status_code=201)
    def create(org_id: int, feedback_id: FeedbackId, response: Response, actor: int = Depends(authenticate)):
        def operation(session, org):
            candidate, created = _create(session, root, profile, org, actor, feedback_id)
            response.status_code = 201 if created else 200
            return _state(candidate)
        response.headers["Cache-Control"] = "no-store"
        return mutating(org_id, actor, operation)

    @router.get(feedback_path)
    def from_feedback(org_id: int, feedback_id: FeedbackId, response: Response, actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            require_organization_admin(session, actor, org_id)
            report = _report(session, org_id, feedback_id)
            duplicate = _feedback_decision(session, report, "DUPLICATE") if report.review_status == "DUPLICATE" else None
            primary = duplicate.duplicate_of_feedback_id if duplicate is not None else feedback_id
            row = _by_feedback(session, org_id, primary)
            if row is None:
                raise not_found()
            if row.status == "DUPLICATE":
                event = session.get(CandidateEvent, (row.case_id, row.event_version))
                row = _candidate(session, org_id, event.evidence["duplicate_of_case_id"])
            versions = session.scalars(select(DatasetVersion.version).where(DatasetVersion.case_id == row.case_id)
                                       .order_by(DatasetVersion.id)).all()
            return {**_state(row), "dataset_versions": versions}

    @router.get(candidate_path)
    def detail(org_id: int, case_id: CaseId, response: Response, actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            row = _candidate(session, org_id, case_id)
            draft = _read_draft(session, org, actor, row.case_id, row.revision) if row.revision != 0 else None
            report = _report(session, org_id, row.source_feedback_id)
            events = session.scalars(select(CandidateEvent).where(CandidateEvent.case_id == case_id)
                                     .order_by(CandidateEvent.event_version)).all()
            return {**_state(row), "trace_id": report.trace_id, "request_id": report.request_id,
                    "original_answer_message_id": report.answer_message_id, "feedback_type": report.feedback_type,
                    "draft": draft.draft if draft is not None else None,
                    "assessment": draft.assessment if draft is not None else None,
                    "events": [{"event_version": item.event_version, "revision": item.revision, "actor_id": item.actor_id,
                                "previous_status": item.previous_status, "status": item.status, "reason": item.reason,
                                "created_at": item.created_at.replace(tzinfo=timezone.utc).isoformat()} for item in events]}

    @router.get(candidate_path + "/revisions/{number}")
    def revision(org_id: int, case_id: CaseId, number: Annotated[int, Path(ge=1)], response: Response,
                 actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            row = _candidate(session, org.id, case_id)
            item = _read_draft(session, org, actor, row.case_id, number)
            return {"case_id": case_id, "case_revision": number, "author_id": item.author_id,
                    "draft": item.draft, "assessment": item.assessment}

    @router.put(candidate_path + "/draft")
    def draft(org_id: int, case_id: CaseId, data: SaveDraft, response: Response, actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        return mutating(org_id, actor, lambda session, org: _draft(
            session, root, profile, org, actor, _candidate(session, org.id, case_id), data))

    @router.post(candidate_path + "/review")
    def review(org_id: int, case_id: CaseId, data: Review, response: Response, actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        return mutating(org_id, actor, lambda session, org: _review(
            session, root, profile, org, actor, _candidate(session, org.id, case_id), data))

    @router.post(candidate_path + "/promote", status_code=201)
    def promote(org_id: int, case_id: CaseId, data: Promote, response: Response, actor: int = Depends(authenticate)):
        def operation(session, org):
            version, created = _promote(session, root, profile, org, actor, _candidate(session, org.id, case_id), data)
            response.status_code = 201 if created else 200
            return version
        response.headers["Cache-Control"] = "no-store"
        return mutating(org_id, actor, operation)

    @router.get(version_path)
    def metadata(org_id: int, version: VersionId, response: Response, actor: int = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            return read_dataset_version(session, org, actor, version)[2]

    @router.get(version_path + "/manifest")
    def manifest(org_id: int, version: VersionId, actor: int = Depends(authenticate)):
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            _, raw, record = read_dataset_version(session, org, actor, version)
            return Response(raw, media_type="application/json", headers={
                "Cache-Control": "no-store", "ETag": f'"{record["manifest_sha256"]}"'})

    @router.get(version_path + "/assets")
    def asset(org_id: int, version: VersionId, path: Annotated[str, Query(max_length=300)],
              actor: int = Depends(authenticate)):
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            raw = read_dataset_asset(session, org, actor, version, path)
            return Response(raw, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})

    return router
