"""Only authenticated humans can confirm/reject; neither operation is a model tool."""
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from app.order_report_intents import (
    ReportIntentConflict, decide_order_report_intent, find_report_intent_for_ai_call, read_order_report_intent,
)
from app.order_report_api import ReportRoute


class IntentDecision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


def _error(error):
    if isinstance(error, ReportIntentConflict):
        return HTTPException(409, detail={"code": error.code})
    if isinstance(error, LookupError):
        return HTTPException(404, detail={"code": "REPORT_INTENT_NOT_FOUND"})
    if isinstance(error, PermissionError):
        return HTTPException(403, detail={"code": "REPORT_SCOPE_FORBIDDEN"})
    if isinstance(error, ValueError):
        return HTTPException(422, detail={"code": "INVALID_REPORT_INTENT_REQUEST"})
    return HTTPException(503, detail={"code": "REPORT_DEPENDENCY_ERROR"})


def build_report_intent_router(engine_provider, get_current_user):
    router = APIRouter(prefix="/order-report-intents", route_class=ReportRoute)

    @router.get("/by-ai-call/{ai_run_id}/{model_call_count}/{tool_call_index}")
    def locate(ai_run_id: int = Path(gt=0), model_call_count: int = Path(gt=0),
               tool_call_index: int = Path(ge=0), current_user=Depends(get_current_user)):
        try:
            return find_report_intent_for_ai_call(engine_provider(), current_user.id, ai_run_id, model_call_count, tool_call_index)
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise _error(error) from None

    @router.get("/{intent_id}")
    def detail(intent_id: int = Path(gt=0), current_user=Depends(get_current_user)):
        try:
            return read_order_report_intent(engine_provider(), current_user.id, intent_id)
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise _error(error) from None

    def decision(approved, data, intent_id, current_user):
        try:
            return decide_order_report_intent(engine_provider(), current_user.id, intent_id, approved=approved)
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise _error(error) from None

    @router.post("/{intent_id}/confirm")
    def confirm(data: IntentDecision, intent_id: int = Path(gt=0), current_user=Depends(get_current_user)):
        return decision(True, data, intent_id, current_user)

    @router.post("/{intent_id}/reject")
    def reject(data: IntentDecision, intent_id: int = Path(gt=0), current_user=Depends(get_current_user)):
        return decision(False, data, intent_id, current_user)

    return router
