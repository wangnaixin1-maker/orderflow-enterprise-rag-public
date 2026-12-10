"""Model proposals and explicit human decisions, independent of delivery recovery.

Mutations lock User -> Intent -> (existing report/dispatch via submission core).
The same Session owns decision + run + dispatch, with no broker/file side effects.
"""
from datetime import datetime, timedelta, timezone
from uuid import UUID,uuid5,NAMESPACE_URL
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai_models import AIConversation, AIRun
from app.models import OrderReportIntent, OrderReportRun, User
from app.order_report_service import (
    _submit_order_report_in_session, normalize_order_report_scope, order_report_fingerprint,
)


class ReportIntentConflict(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _positive(value):
    if type(value) is not int or value <= 0:
        raise ValueError("编号必须是正整数")


def _user(session, user_id, *, lock=False):
    _positive(user_id)
    user = session.get(User, user_id, with_for_update=lock)
    if user is None:
        raise LookupError("REPORT_INTENT_NOT_FOUND")
    return user


def _check_scope(user, intent):
    if intent.requester_id != user.id:
        raise LookupError("REPORT_INTENT_NOT_FOUND")
    filters = intent.filters
    if (type(filters) is not dict or set(filters) != {"user_id", "status"}
            or order_report_fingerprint(filters) != intent.request_fingerprint):
        raise RuntimeError("INVALID_INTENT_SCOPE")
    if user.role != "admin" and filters["user_id"] != user.id:
        raise PermissionError("REPORT_SCOPE_REVOKED")
    if normalize_order_report_scope(user, **filters) != filters:
        raise PermissionError("REPORT_SCOPE_REVOKED")
    if intent.status not in {"PENDING_CONFIRMATION", "CONFIRMED", "REJECTED"}:
        raise RuntimeError("INVALID_INTENT_STATUS")
    if intent.origin_type=='EXTERNAL':
        if intent.external_request_key is None or any(v is not None for v in [intent.ai_run_id,intent.model_call_count,intent.tool_call_index]):
            raise RuntimeError('INVALID_INTENT_ORIGIN')
    elif intent.origin_type!='AI_RUN' or intent.ai_run_id is None or intent.external_request_key is not None:
        raise RuntimeError('INVALID_INTENT_ORIGIN')


def _view(intent):
    result=dict(intent_id=intent.id, tool_name="submit_order_report", requester_id=intent.requester_id,
                ai_run_id=intent.ai_run_id, model_call_count=intent.model_call_count,
                tool_call_index=intent.tool_call_index, request_key=intent.request_key,
                request_fingerprint=intent.request_fingerprint, filters=dict(intent.filters),
                status=intent.status, report_run_id=intent.report_run_id,
                created_at=intent.created_at.isoformat(), expires_at=intent.expires_at.isoformat(),
                decided_at=intent.decided_at.isoformat() if intent.decided_at else None,
                expired=datetime.now(timezone.utc) >= intent.expires_at)
    if intent.origin_type=='EXTERNAL':result['origin_type']='EXTERNAL'
    return result


def report_intents_for_conversation(session, current_user_id, conversation_id, *, run_id=None):
    """Read only authorized current intent state for saved assistant messages."""
    _positive(current_user_id);_positive(conversation_id)
    if run_id is not None:_positive(run_id)
    user=_user(session,current_user_id)
    statement=(select(AIRun.assistant_message_id,OrderReportIntent)
        .join(OrderReportIntent,OrderReportIntent.ai_run_id==AIRun.id)
        .join(AIConversation,AIConversation.id==AIRun.conversation_id)
        .where(AIConversation.id==conversation_id,AIConversation.user_id==current_user_id,
               AIRun.assistant_message_id.is_not(None),OrderReportIntent.requester_id==current_user_id))
    if run_id is not None:statement=statement.where(AIRun.id==run_id)
    result={}
    for message_id,intent in session.execute(statement.order_by(OrderReportIntent.id)):
        try:_check_scope(user,intent)
        except (LookupError,PermissionError,ValueError,RuntimeError,TypeError):continue
        result.setdefault(message_id,[]).append(_view(intent))
    return result


def propose_external_order_report(engine,current_user_id:int,*,request_key:str,status=None,user_id=None)->dict:
    """A trusted connector supplies its journaled key; no internal AIRun is invented."""
    if type(request_key) is not str:raise ValueError('Invalid connector request key')
    try:
        canonical=str(UUID(request_key))
        if canonical!=request_key:raise ValueError()
    except (ValueError,AttributeError):raise ValueError('Invalid connector request key') from None
    stable=str(uuid5(NAMESPACE_URL,'orderflow/external/accio-work/'+canonical))
    with Session(engine) as session,session.begin():
        user=_user(session,current_user_id,lock=True)
        filters=normalize_order_report_scope(user,status=status,user_id=user_id)
        fingerprint=order_report_fingerprint(filters)
        existing=session.scalar(select(OrderReportIntent).where(OrderReportIntent.requester_id==user.id,
            OrderReportIntent.external_request_key==canonical).with_for_update())
        if existing:
            _check_scope(user,existing)
            if existing.request_fingerprint!=fingerprint:raise ReportIntentConflict('REPORT_INTENT_REQUEST_CONFLICT')
            return dict(_view(existing),created=False)
        intent=OrderReportIntent(requester_id=user.id,origin_type='EXTERNAL',external_request_key=canonical,
            ai_run_id=None,model_call_count=None,tool_call_index=None,request_key=stable,
            filters=filters,request_fingerprint=fingerprint,status='PENDING_CONFIRMATION',
            expires_at=datetime.now(timezone.utc)+timedelta(minutes=5))
        session.add(intent);session.flush()
        return dict(_view(intent),created=True)


def propose_order_report(engine, current_user_id: int, *, ai_run_id: int,
                         model_call_count: int, tool_call_index: int, request_key: str,
                         status=None, user_id=None) -> dict:
    from app.order_report_tools import build_order_report_tool_request_key
    expected_key = build_order_report_tool_request_key(ai_run_id, model_call_count, tool_call_index)
    if request_key != expected_key:
        raise ValueError("报表意图必须使用原逻辑调用键")
    with Session(engine) as session, session.begin():
        user = _user(session, current_user_id, lock=True)
        filters = normalize_order_report_scope(user, status=status, user_id=user_id)
        fingerprint = order_report_fingerprint(filters)
        intent = session.scalar(select(OrderReportIntent).where(
            OrderReportIntent.requester_id == user.id, OrderReportIntent.request_key == expected_key,
        ).with_for_update())
        run = session.get(AIRun, ai_run_id)
        conversation = session.get(AIConversation, run.conversation_id) if run else None
        if conversation is None or conversation.user_id != user.id:
            raise LookupError("AI_RUN_NOT_FOUND")
        if intent is not None:
            _check_scope(user, intent)
            if intent.request_fingerprint != fingerprint:
                raise ReportIntentConflict("REPORT_INTENT_REQUEST_CONFLICT")
            return dict(_view(intent), created=False)
        if run.status != "RUNNING":
            raise PermissionError("报表意图缺少活动的可信运行")
        intent = OrderReportIntent(
            requester_id=user.id, ai_run_id=ai_run_id, model_call_count=model_call_count,
            tool_call_index=tool_call_index, request_key=expected_key,
            filters=filters, request_fingerprint=fingerprint, status="PENDING_CONFIRMATION",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        session.add(intent)
        session.flush()
        return dict(_view(intent), created=True)


def read_order_report_intent(engine, current_user_id: int, intent_id: int) -> dict:
    _positive(intent_id)
    with Session(engine) as session:
        user = _user(session, current_user_id)
        intent = session.get(OrderReportIntent, intent_id)
        if intent is None:
            raise LookupError("REPORT_INTENT_NOT_FOUND")
        _check_scope(user, intent)
        return _view(intent)


def find_report_intent_for_ai_call(engine, current_user_id, ai_run_id, model_call_count, tool_call_index):
    from app.order_report_tools import build_order_report_tool_request_key
    key = build_order_report_tool_request_key(ai_run_id, model_call_count, tool_call_index)
    with Session(engine) as session:
        user = _user(session, current_user_id)
        owner = session.scalar(select(AIConversation.user_id).join(AIRun, AIRun.conversation_id == AIConversation.id)
                               .where(AIRun.id == ai_run_id))
        if owner != user.id:
            raise LookupError("REPORT_INTENT_NOT_FOUND")
        intent = session.scalar(select(OrderReportIntent).where(
            OrderReportIntent.requester_id == user.id, OrderReportIntent.request_key == key))
        if intent is None:
            raise LookupError("REPORT_INTENT_NOT_FOUND")
        _check_scope(user, intent)
        return _view(intent)


def decide_order_report_intent(engine, current_user_id: int, intent_id: int, *, approved: bool) -> dict:
    _positive(intent_id)
    if type(approved) is not bool:
        raise ValueError("确认选择必须是布尔值")
    with Session(engine) as session, session.begin():
        user = _user(session, current_user_id, lock=True)
        intent = session.get(OrderReportIntent, intent_id, with_for_update=True)
        if intent is None:
            raise LookupError("REPORT_INTENT_NOT_FOUND")
        _check_scope(user, intent)
        target = "CONFIRMED" if approved else "REJECTED"
        if intent.status != "PENDING_CONFIRMATION":
            if intent.status != target:
                raise ReportIntentConflict("REPORT_INTENT_DECISION_CONFLICT")
            if approved:
                run = session.get(OrderReportRun, intent.report_run_id)
                if (run is None or run.requester_id != user.id or run.request_key != intent.request_key
                        or run.request_fingerprint != intent.request_fingerprint):
                    raise RuntimeError("INVALID_INTENT_REPORT")
            return dict(_view(intent), replayed=True)
        if datetime.now(timezone.utc) >= intent.expires_at:
            raise ReportIntentConflict("REPORT_INTENT_EXPIRED")
        if approved:
            result = _submit_order_report_in_session(
                session, user, request_key=intent.request_key, **intent.filters,
            )
            intent.report_run_id = result["report_run_id"]
        intent.status = target
        intent.decided_at = datetime.now(timezone.utc)
        session.flush()
        return dict(_view(intent), replayed=False)
