"""Formal database-backed report routes, independent of legacy AsyncResult paths."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from app.order_report_artifacts import ArtifactError, validate_artifact
from app.order_report_runtime import read_report
from app.order_report_service import submit_order_report_request
from app.order_report_context import find_report_for_ai_call


class OrderReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_key: str = Field(min_length=1, max_length=64)
    status: Literal["PENDING", "CONFIRMED", "CANCELLED"] | None = None
    user_id: int | None = Field(default=None, gt=0)


def report_error(error):
    if isinstance(error, LookupError):
        return HTTPException(404, detail={"code": "REPORT_NOT_FOUND"})
    if isinstance(error, PermissionError):
        return HTTPException(403, detail={"code": "REPORT_SCOPE_FORBIDDEN"})
    if isinstance(error, ArtifactError):
        code = str(error)
        return HTTPException(410 if code == "REPORT_FILE_MISSING" else 409, detail={"code": code})
    if isinstance(error, ValueError):
        conflict = str(error) == "请求键已用于另一组报表筛选条件"
        return HTTPException(409 if conflict else 422, detail={"code": "REPORT_REQUEST_CONFLICT" if conflict else "INVALID_REPORT_REQUEST"})
    return HTTPException(503, detail={"code": "REPORT_DEPENDENCY_ERROR"})


class ReportRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def guarded(request):
            try:
                return await original(request)
            except SQLAlchemyError as error:
                # Includes failures in the existing login dependency, before the endpoint.
                raise report_error(error) from None
        return guarded


def build_order_report_router(engine_provider, get_current_user):
    router = APIRouter(prefix="/order-report-runs", tags=["order reports"], route_class=ReportRoute)

    @router.get("/by-ai-call/{ai_run_id}/{model_call_count}/{tool_call_index}")
    def by_ai_call(ai_run_id: int, model_call_count: int, tool_call_index: int, current_user=Depends(get_current_user)):
        try:
            run, dispatch = find_report_for_ai_call(engine_provider(), current_user.id, ai_run_id, model_call_count, tool_call_index)
            run.pop("file_path", None)
            return {"run": run, "dispatch": dispatch}
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise report_error(error) from None

    @router.post("")
    def submit(data: OrderReportRequest, response: Response, current_user=Depends(get_current_user)):
        try:
            result = submit_order_report_request(engine_provider(), current_user.id, **data.model_dump())
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise report_error(error) from None
        response.status_code = 201 if result["created"] else 200
        return result

    @router.get("/{run_id}")
    def detail(run_id: int, current_user=Depends(get_current_user)):
        try:
            run, dispatch = read_report(engine_provider(), current_user.id, run_id)
        except (LookupError, PermissionError, ValueError, RuntimeError, SQLAlchemyError) as error:
            raise report_error(error) from None
        # Paths and workbook bytes are only used by the authorized download route.
        run.pop("file_path", None)
        return {"run": run, "dispatch": dispatch}

    @router.get("/{run_id}/download")
    def download(run_id: int, current_user=Depends(get_current_user)):
        try:
            run, dispatch = read_report(engine_provider(), current_user.id, run_id)
            if run["status"] != "SUCCESS":
                raise HTTPException(409, detail={"code": "REPORT_NOT_READY"})
            artifact = validate_artifact(run, require_registered=True)
        except (LookupError, PermissionError, ValueError, RuntimeError, OSError, SQLAlchemyError) as error:
            raise report_error(error) from None
        return Response(content=artifact.data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="order_report_{run_id}.xlsx"'})

    return router
