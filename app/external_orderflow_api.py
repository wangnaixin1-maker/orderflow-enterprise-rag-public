"""Thin external connector routes; identity and business decisions stay in OrderFlow."""
from typing import Literal
from fastapi import APIRouter,Depends,Header,HTTPException,Response,Query
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy.exc import SQLAlchemyError
from app.order_report_intents import propose_external_order_report
from app.order_report_intent_api import _error
from app.order_report_api import ReportRoute

class ExternalReportScope(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    status:Literal['PENDING','CONFIRMED','CANCELLED']|None=None
    user_id:int|None=Field(default=None,gt=0)
    all_users:bool=False

def build_external_orderflow_router(engine_provider,get_current_user):
    router=APIRouter(prefix='/integrations/accio',route_class=ReportRoute)
    @router.get('/stock')
    def stock(sku:str=Query(min_length=1,max_length=64),current_user=Depends(get_current_user)):
        from app.mcp_client import call_mcp_tool_sync
        if not sku.strip():raise HTTPException(422,detail={'code':'INVALID_SKU'})
        try:return call_mcp_tool_sync('get_product_stock',{'sku':sku},current_user_id=current_user.id)
        except ValueError:raise HTTPException(422,detail={'code':'INVALID_SKU'}) from None
        except Exception:raise HTTPException(503,detail={'code':'STOCK_DEPENDENCY_UNAVAILABLE'}) from None
    @router.post('/report-intents')
    def prepare(data:ExternalReportScope,response:Response,request_key:str=Header(alias='Idempotency-Key'),
                current_user=Depends(get_current_user)):
        try:
            if data.all_users and data.user_id is not None:raise ValueError('Choose either all users or one target')
            if data.all_users and current_user.role!='admin':raise PermissionError('All users requires admin')
            target=None if data.all_users else (data.user_id or current_user.id)
            result=propose_external_order_report(engine_provider(),current_user.id,request_key=request_key,status=data.status,user_id=target)
        except (ValueError,LookupError,PermissionError,RuntimeError,SQLAlchemyError) as exc:raise _error(exc) from None
        response.status_code=201 if result['created'] else 200
        return result
    return router
