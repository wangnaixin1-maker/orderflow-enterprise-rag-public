"""Identity-bound, bounded lists. No model, tool dispatch or write transaction."""
from typing import Literal
from fastapi import APIRouter,Depends,HTTPException,Path,Query,Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.models import Order,OrderActionProposal
from app.orders import list_orders_cursor,get_order_details
from app.products import list_products_cursor


def my_orders(session,user_id,*,status=None,last_id=None,page_size=20):
    if status is not None:
        rows=list_orders_cursor(session,user_id,status,last_id,page_size+1)
    else:
        query=select(Order).where(Order.user_id==user_id)
        if last_id is not None:query=query.where(Order.id<last_id)
        rows=list(session.scalars(query.order_by(Order.id.desc()).limit(page_size+1)))
    page=rows[:page_size]
    return {'items':[{'id':r.id,'status':r.status,'total_amount':format(r.total_amount,'.2f')} for r in page],
        'next_last_id':page[-1].id if len(rows)>page_size else None,
        'query':{'user_id':user_id,'status':status,'page_size':page_size}}


def my_order_detail(session,user_id,order_id,current_user):
    row=session.get(Order,order_id)
    if row is None or row.user_id!=user_id:raise HTTPException(status_code=404,detail='订单不存在或无权访问')
    result=get_order_details(session,order_id,current_user)
    result['action_proposals']=[dict(id=p.id,action=p.action,status=p.status,expires_at=p.expires_at) for p in session.scalars(select(OrderActionProposal).where(OrderActionProposal.order_id==order_id,OrderActionProposal.requester_id==user_id).order_by(OrderActionProposal.id.desc()).limit(10))]
    return result


def product_page(session,*,q='',last_id=None,page_size=20):
    rows=list_products_cursor(session,q=q,last_id=last_id,page_size=page_size+1);page=rows[:page_size]
    return {'items':[{'id':r.id,'sku':r.sku,'name':r.name,'price':format(r.price,'.2f'),'stock':r.stock,'is_active':bool(r.is_active)} for r in page],
        'next_last_id':page[-1].id if len(rows)>page_size else None,'query':{'q':q,'page_size':page_size}}


def build_read_only_catalog_router(engine,get_current_user):
    router=APIRouter(prefix='/workspace',tags=['workspace-readonly'])
    from app.workspace_navigation import build_navigation_router
    def keys(request,allowed):
        if set(request.query_params)-set(allowed):raise HTTPException(status_code=422,detail='请求包含不支持的查询参数')
    @router.get('/orders')
    def orders(request:Request,status:Literal['PENDING','CONFIRMED','SHIPPED','CANCELLED']|None=None,
               last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),current_user=Depends(get_current_user)):
        keys(request,{'status','last_id','page_size'})
        with Session(engine) as session:return my_orders(session,current_user.id,status=status,last_id=last_id,page_size=page_size)
    @router.get('/orders/{order_id}')
    def detail(request:Request,order_id:int=Path(gt=0),current_user=Depends(get_current_user)):
        keys(request,set())
        with Session(engine) as session:return my_order_detail(session,current_user.id,order_id,current_user)
    @router.get('/products')
    def products(request:Request,q:str=Query('',max_length=100),last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),current_user=Depends(get_current_user)):
        keys(request,{'q','last_id','page_size'})
        with Session(engine) as session:return product_page(session,q=q.strip(),last_id=last_id,page_size=page_size)
    router.include_router(build_navigation_router(engine,get_current_user))
    return router
