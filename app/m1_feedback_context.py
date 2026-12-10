"""Read the reported turn and original diagnostic snapshot within current M1 scope."""

from dataclasses import replace
from hashlib import file_digest
import json

from fastapi import HTTPException
from pydantic import ValidationError

from app.ai_models import AIConversation, AIMessage
from app.document_models import DocumentVersion
from app.document_paths import stored_path
from app.m1_access import ConversationScope, resolve_search_scope
from app.m1_answer import _attested
from app.m1_feedback import _answer_for
from app.m1_feedback_models import FeedbackReviewContext
from app.m1_retrieval import published_scope
from app.m5_evidence_package import EvidencePackage
from app.parser_adapter import MAX_SOURCE_BYTES


def _original_is_current(session, root, document_id, version_id, checked):
    key = (document_id, version_id)
    if key not in checked:
        version = session.get(DocumentVersion, version_id)
        valid = False
        if version is not None and version.document_id == document_id:
            try:
                source = stored_path(root, version.storage_path)
                if source.stat().st_size <= MAX_SOURCE_BYTES:
                    with source.open("rb") as stream:
                        valid = file_digest(stream, "sha256").hexdigest() == version.sha256
            except (OSError, ValueError):
                pass
        checked[key] = valid
    return checked[key]


def _source_status(session, root, profile, scope, receipts, checked):
    if not isinstance(receipts, (list, tuple)):
        return "UNAVAILABLE"
    for receipt in receipts:
        if (not isinstance(receipt, (list, tuple)) or len(receipt) != 7
                or any(type(item) is not int or item <= 0 for item in receipt[:5])
                or not all(isinstance(item, str) for item in receipt[5:])):
            return "UNAVAILABLE"
        if receipt[0] != scope.organization_id or receipt[1] not in scope.knowledge_base_ids:
            return "ACCESS_RESTRICTED"
    if not receipts:
        return "NO_EVIDENCE"
    if not _attested(published_scope(session, profile, scope), receipts):
        return "STALE"
    if not all(_original_is_current(session, root, receipt[2], receipt[3], checked) for receipt in receipts):
        return "STALE"
    return "CURRENT"


def _with_original_url(data, organization_id, version_id):
    return {**data, "original_url": f"/m1/organizations/{organization_id}/versions/{version_id}/file"}


def _package_view(raw, org_id, receipts):
    try:
        package = EvidencePackage.model_validate_json(json.dumps(raw))
    except (TypeError, ValidationError):
        return None
    bound = {tuple(receipt[2:]) for receipt in receipts}
    if any((source.document_id, source.document_version_id, source.index_run_id, source.point_id,
            source.payload_sha256) not in bound for source in package.visible_sources):
        return None
    data = package.model_dump(mode="json")
    data["items"] = [_with_original_url(item, org_id, item["source"]["document_version_id"]) for item in data["items"]]
    return data


def _diagnostics(session, root, profile, scope, run_id, receipts, view, checked):
    record = session.get(FeedbackReviewContext, run_id)
    if record is None:
        return
    snapshot = record.snapshot
    ranking = snapshot["ranking"]
    if ranking is None:
        view["ranking"] = {"status": "NOT_APPLICABLE", "items": None}
    else:
        status = _source_status(session, root, profile, scope, [item["receipt"] for item in ranking], checked)
        view["ranking"] = {"status": status, "items": None}
        if status in ("CURRENT", "NO_EVIDENCE"):
            entries = []
            for item in ranking:
                _, library_id, document_id, version_id, index_run_id, point_id, _ = item["receipt"]
                metadata = {"rank": item["rank"], "chunk_id": item["chunk_id"], "knowledge_base_id": library_id,
                            "document_id": document_id, "version_id": version_id, "index_run_id": index_run_id,
                            "point_id": point_id}
                entries.append(_with_original_url(metadata, scope.organization_id, version_id))
            view["ranking"]["items"] = entries
    if snapshot["package"] is None:
        view["evidence_package"]["status"] = "NOT_APPLICABLE"
        return
    package = _package_view(snapshot["package"], scope.organization_id, receipts)
    if package is not None:
        view["evidence_package"] = {"status": "CAPTURED", "value": package}


def read_review_context(session, root, profile, organization_id, user_id, feedback):
    view = {"request": {"status": "UNAVAILABLE", "question": None, "answer": None, "citations": []},
            "trace": {"id": feedback.trace_id, "status": "REFERENCE_ONLY" if feedback.trace_id else "UNAVAILABLE"},
            "permission_scope": {"organization_id": organization_id, "reviewer_role": "ADMIN",
                                 "evidence_library_ids": []},
            "ranking": {"status": "UNAVAILABLE", "items": None},
            "evidence_package": {"status": "UNAVAILABLE", "value": None}}
    if feedback.linked_run_id is None:
        return view
    conversation = session.get(AIConversation, feedback.conversation_id)
    binding = session.get(ConversationScope, feedback.conversation_id)
    if (conversation is None or conversation.user_id != feedback.reporter_user_id
            or binding is None or binding.organization_id != organization_id):
        return view
    run = _answer_for(session, organization_id, feedback.conversation_id, feedback.request_id)
    if run is None or (run.id, run.assistant_message_id) != (feedback.linked_run_id, feedback.answer_message_id):
        return view
    question = session.get(AIMessage, run.user_message_id)
    answer = session.get(AIMessage, run.assistant_message_id)
    if question is None or question.role != "user" or question.conversation_id != feedback.conversation_id:
        return view
    try:
        reviewer_scope = resolve_search_scope(session, user_id, organization_id)
        reporter_scope = resolve_search_scope(session, feedback.reporter_user_id, organization_id)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        view["request"]["status"] = "ACCESS_RESTRICTED"
        return view
    scope = replace(reviewer_scope, knowledge_base_ids=reviewer_scope.knowledge_base_ids & reporter_scope.knowledge_base_ids)
    data = answer.chat_context
    checked = {}
    receipts = data.get("receipts")
    status = _source_status(session, root, profile, scope, receipts, checked)
    view["request"]["status"] = status
    if status not in ("CURRENT", "NO_EVIDENCE"):
        view["evidence_package"]["status"] = status
        view["ranking"]["status"] = status
        return view
    result = data.get("result", {})
    sources = {tuple(receipt[2:5]) for receipt in receipts}
    citations = result.get("citations", [])
    if any((item["document_id"], item["document_version_id"], item["index_run_id"]) not in sources for item in citations):
        view["request"]["status"] = "UNAVAILABLE"
        return view
    view["request"].update(question=question.content, answer=answer.content, publication_status=result.get("answer_status"),
                           citations=[_with_original_url(item, organization_id, item["document_version_id"])
                                      for item in citations])
    view["permission_scope"]["evidence_library_ids"] = sorted({receipt[1] for receipt in receipts})
    _diagnostics(session, root, profile, scope, run.id, receipts, view, checked)
    return view
