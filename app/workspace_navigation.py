"""Read models for business navigation. JWT identity, bounded SQL, no commits/models."""
from datetime import datetime,timezone
from typing import Literal
from fastapi import APIRouter,Depends,HTTPException,Path,Query,Request
from sqlalchemy import select,func,and_,or_,case
from sqlalchemy.orm import Session
from app.models import Order,OrderReportRun,OrderReportDispatch,OrderReportIntent
from app.document_models import Document,DocumentVersion,DocumentProcessingRun,DocumentIndexRun,PurchaseOrderReview
from app.document_service import document_search_reason_from_rows,public_document_index_status

def newest(model,column,other):
    return select(model.id).where(column==other).order_by(model.id.desc()).limit(1).correlate_except(model).scalar_subquery()

def document_query(actor):
    version=select(DocumentVersion.id).where(DocumentVersion.document_id==Document.id).order_by(DocumentVersion.version_number.desc(),DocumentVersion.id.desc()).limit(1).correlate(Document).scalar_subquery()
    return (select(Document,DocumentVersion,DocumentProcessingRun,DocumentIndexRun,PurchaseOrderReview,Order)
        .outerjoin(DocumentVersion,and_(DocumentVersion.document_id==Document.id,DocumentVersion.id==version))
        .outerjoin(DocumentProcessingRun,and_(DocumentProcessingRun.document_version_id==DocumentVersion.id,DocumentProcessingRun.id==newest(DocumentProcessingRun,DocumentProcessingRun.document_version_id,DocumentVersion.id)))
        .outerjoin(DocumentIndexRun,and_(DocumentIndexRun.document_version_id==DocumentVersion.id,DocumentIndexRun.id==newest(DocumentIndexRun,DocumentIndexRun.document_version_id,DocumentVersion.id)))
        .outerjoin(PurchaseOrderReview,and_(PurchaseOrderReview.document_version_id==DocumentVersion.id,PurchaseOrderReview.processing_run_id==DocumentProcessingRun.id,PurchaseOrderReview.id==select(PurchaseOrderReview.id).where(PurchaseOrderReview.document_version_id==DocumentVersion.id,PurchaseOrderReview.processing_run_id==DocumentProcessingRun.id).order_by(PurchaseOrderReview.id.desc()).limit(1).correlate_except(PurchaseOrderReview).scalar_subquery()))
        .outerjoin(Order,Order.source_document_version_id==DocumentVersion.id).where(Document.user_id==actor))

def document_row(row):
    d,v,p,i,r,o=row
    reason=document_search_reason_from_rows(v,purpose=d.purpose,source=p,run=i)
    return dict(id=d.id,title=d.title,purpose=d.purpose,can_view=True,can_search=reason=='READY',search_reason=reason,
        latest_version=None if v is None else dict(version_id=v.id,version_number=v.version_number,original_filename=v.original_filename,file_size=v.file_size,parse_status=v.parse_status,latest_processing_run_id=p.id if p else None,latest_index_run=public_document_index_status(i) if i else None),
        parse_status=p.status if p else 'NOT_STARTED',review_id=r.id if r else None,review_status=r.status if r else None,order_id=o.id if o else None)

def review_query(actor,scope):
    return (select(PurchaseOrderReview,Document,DocumentVersion,Order).join(DocumentVersion,DocumentVersion.id==PurchaseOrderReview.document_version_id)
        .join(Document,Document.id==DocumentVersion.document_id).join(DocumentProcessingRun,DocumentProcessingRun.id==PurchaseOrderReview.processing_run_id).outerjoin(Order,Order.source_document_version_id==DocumentVersion.id)
        .where(Document.purpose=='PURCHASE_ORDER',DocumentProcessingRun.document_version_id==DocumentVersion.id,DocumentProcessingRun.status=='SUCCESS',PurchaseOrderReview.assigned_reviewer_id==actor if scope=='assigned' else Document.user_id==actor))

def review_row(row,actor):
    r,d,v,o=row
    return dict(id=r.id,title=d.title,document_id=d.id,document_version_id=v.id,processing_run_id=r.processing_run_id,
        version_number=v.version_number,current_revision=r.current_revision,status=r.status,assigned_to_me=r.assigned_reviewer_id==actor,
        owned_by_me=d.user_id==actor,order_id=o.id if o and o.user_id==actor else None,order_created=o is not None)

def page(session,statement,column,last_id,size,render):
    total=session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    if last_id is not None:statement=statement.where(column<last_id)
    rows=session.execute(statement.order_by(column.desc()).limit(size+1)).all();items=[render(r) for r in rows[:size]]
    return dict(items=items,total=total,next_last_id=items[-1]['id'] if len(rows)>size else None)

def intent_status(now):
    return case((and_(OrderReportIntent.status=='PENDING_CONFIRMATION',OrderReportIntent.expires_at<=now),'EXPIRED'),else_=OrderReportIntent.status)

def build_navigation_router(engine,get_current_user):
    router=APIRouter(tags=['workspace-navigation'])
    def keys(request,allowed):
        if set(request.query_params)-set(allowed):raise HTTPException(422,detail='不支持的查询参数')
    @router.get('/purchases')
    @router.get('/documents')
    def documents(request:Request,purpose:Literal['KNOWLEDGE','PURCHASE_ORDER']|None=None,q:str=Query('',max_length=100),last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),user=Depends(get_current_user)):
        keys(request,{'purpose','q','last_id','page_size'});statement=document_query(user.id)
        if request.scope['route'].path.endswith('/purchases'):
            purpose='PURCHASE_ORDER'
        if purpose:statement=statement.where(Document.purpose==purpose)
        if q.strip():statement=statement.where(Document.title.contains(q.strip(),autoescape=True))
        with Session(engine) as s:return page(s,statement,Document.id,last_id,page_size,document_row)
    @router.get('/reviews')
    def reviews(request:Request,scope:Literal['assigned','requested']='assigned',status:Literal['PENDING_REVIEW','RETURNED','APPROVED']|None=None,last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),user=Depends(get_current_user)):
        keys(request,{'scope','status','last_id','page_size'});statement=review_query(user.id,scope)
        if status:statement=statement.where(PurchaseOrderReview.status==status)
        with Session(engine) as s:return page(s,statement,PurchaseOrderReview.id,last_id,page_size,lambda r:review_row(r,user.id))
    @router.get('/reviews/{review_id}/links')
    def review_links(review_id:int=Path(gt=0),user=Depends(get_current_user)):
        with Session(engine) as s:
            stmt=review_query(user.id,'assigned').where(PurchaseOrderReview.id==review_id)
            row=s.execute(stmt).first() or s.execute(review_query(user.id,'requested').where(PurchaseOrderReview.id==review_id)).first()
            if not row:raise HTTPException(404,detail='审核不存在或无权查看')
            return review_row(row,user.id)
    @router.get('/report-intents')
    def intents(request:Request,status:Literal['PENDING_CONFIRMATION','CONFIRMED','REJECTED','EXPIRED']|None=None,last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),user=Depends(get_current_user)):
        keys(request,{'status','last_id','page_size'});now=datetime.now(timezone.utc);effective=intent_status(now)
        statement=select(OrderReportIntent,effective.label('effective_status')).where(OrderReportIntent.requester_id==user.id)
        if status:statement=statement.where(effective==status)
        with Session(engine) as s:return page(s,statement,OrderReportIntent.id,last_id,page_size,lambda row:dict(id=row[0].id,status=row[1],stored_status=row[0].status,filters=row[0].filters,expires_at=row[0].expires_at,report_run_id=row[0].report_run_id))
    @router.get('/reports')
    def reports(request:Request,status:Literal['PENDING','RUNNING','SUCCESS','FAILED']|None=None,last_id:int|None=Query(None,gt=0),page_size:int=Query(20,ge=1,le=100),user=Depends(get_current_user)):
        keys(request,{'status','last_id','page_size'});statement=select(OrderReportRun,OrderReportDispatch).outerjoin(OrderReportDispatch,OrderReportDispatch.report_run_id==OrderReportRun.id).where(OrderReportRun.requester_id==user.id)
        if status:statement=statement.where(OrderReportRun.status==status)
        with Session(engine) as s:return page(s,statement,OrderReportRun.id,last_id,page_size,lambda row:dict(id=row[0].id,status=row[0].status,filters=row[0].filters,row_count=row[0].row_count,created_at=row[0].created_at,dispatch_status=row[1].status if row[1] else None))
    @router.get('/home')
    def home(user=Depends(get_current_user)):
        with Session(engine) as s:
            assigned=page(s,review_query(user.id,'assigned').where(PurchaseOrderReview.status=='PENDING_REVIEW'),PurchaseOrderReview.id,None,4,lambda row:review_row(row,user.id))
            returned=page(s,review_query(user.id,'requested').where(PurchaseOrderReview.status=='RETURNED'),PurchaseOrderReview.id,None,4,lambda row:review_row(row,user.id))
            pending=select(OrderReportIntent).where(OrderReportIntent.requester_id==user.id,intent_status(datetime.now(timezone.utc))=='PENDING_CONFIRMATION')
            intents_count=s.scalar(select(func.count()).select_from(pending.subquery()))
            intents_rows=list(s.scalars(pending.order_by(OrderReportIntent.id.desc()).limit(4)))
            orders=list(s.scalars(select(Order).where(Order.user_id==user.id).order_by(Order.id.desc()).limit(4)))
            return dict(assigned_reviews=assigned,returned_reviews=returned,pending_intents=dict(total=intents_count,items=[dict(id=r.id,filters=r.filters,expires_at=r.expires_at) for r in intents_rows]),recent_orders=[dict(id=r.id,status=r.status,total_amount=format(r.total_amount,'.2f')) for r in orders])
    @router.get('/purchases/{document_id}')
    @router.get('/documents/{document_id}')
    def document_detail(request:Request,document_id:int=Path(gt=0),version_id:int|None=Query(None,gt=0),index_run_id:int|None=Query(None,gt=0),processing_run_id:int|None=Query(None,gt=0),chunk_id:str|None=Query(None,max_length=200),user=Depends(get_current_user)):
        keys(request,{'version_id','index_run_id','processing_run_id','chunk_id'})
        with Session(engine) as s:
            d=s.get(Document,document_id)
            purchase_route=request.scope['route'].path.endswith('/purchases/{document_id}')
            if not d or d.user_id!=user.id or (purchase_route and d.purpose!='PURCHASE_ORDER'):raise HTTPException(404,detail='文档不存在或无权查看')
            latest=s.scalar(select(DocumentVersion).where(DocumentVersion.document_id==d.id).order_by(DocumentVersion.version_number.desc(),DocumentVersion.id.desc()).limit(1))
            v=s.get(DocumentVersion,version_id) if version_id else latest
            if not v or v.document_id!=d.id:raise HTTPException(404,detail='文档版本不存在')
            i=s.get(DocumentIndexRun,index_run_id) if index_run_id else s.scalar(select(DocumentIndexRun).where(DocumentIndexRun.document_version_id==v.id).order_by(DocumentIndexRun.id.desc()).limit(1))
            if index_run_id and (not i or i.document_version_id!=v.id):raise HTTPException(404,detail='来源索引不属于此版本')
            pid=processing_run_id or (i.source_processing_run_id if index_run_id else None)
            p=s.get(DocumentProcessingRun,pid) if pid else s.scalar(select(DocumentProcessingRun).where(DocumentProcessingRun.document_version_id==v.id).order_by(DocumentProcessingRun.id.desc()).limit(1))
            if (pid and (not p or p.document_version_id!=v.id)) or (processing_run_id and index_run_id and i.source_processing_run_id!=processing_run_id):raise HTTPException(404,detail='来源解析不属于此版本或索引')
            r=s.scalar(select(PurchaseOrderReview).where(PurchaseOrderReview.document_version_id==v.id,PurchaseOrderReview.processing_run_id==p.id).order_by(PurchaseOrderReview.id.desc()).limit(1)) if p else None
            o=s.scalar(select(Order).where(Order.source_document_version_id==v.id))
            result=document_row((d,v,p,i,r,o));result['historical']=v.id!=latest.id;result['document_id']=d.id
            if index_run_id or processing_run_id:
                latest_p=s.scalar(select(DocumentProcessingRun).where(DocumentProcessingRun.document_version_id==v.id).order_by(DocumentProcessingRun.id.desc()).limit(1))
                latest_i=s.scalar(select(DocumentIndexRun).where(DocumentIndexRun.document_version_id==v.id).order_by(DocumentIndexRun.id.desc()).limit(1))
                reason=document_search_reason_from_rows(v,purpose=d.purpose,source=latest_p,run=latest_i)
                result.update(can_search=reason=='READY',search_reason=reason)
            if result['historical']:result.update(can_search=False,search_reason='HISTORICAL_VERSION')
            result['processing_run_id']=p.id if p else None;result['index_run_id']=i.id if i else None
            result['versions']=[dict(id=x.id,version_number=x.version_number) for x in s.scalars(select(DocumentVersion).where(DocumentVersion.document_id==d.id).order_by(DocumentVersion.version_number.desc()).limit(100))]
            path=p.result_path if p and p.status=='SUCCESS' else None;vid=v.id;size=i.chunk_size if i else None;overlap=i.overlap if i else None
        if chunk_id:
            if not path or not index_run_id:raise HTTPException(404,detail='来源片段不可定位')
            from app.purchase_order_service import read_purchase_order_segments
            from app.rag_ingest import build_document_chunks
            try:
                chunks=build_document_chunks(dict(document_version_id=vid,segments=read_purchase_order_segments(vid,path)),size,overlap)
                chunk=next((c for c in chunks if c['chunk_id']==chunk_id),None)
            except (ValueError,OSError):raise HTTPException(404,detail='来源片段不可读取') from None
            if not chunk:raise HTTPException(404,detail='来源片段不存在')
            result['source_chunk']=chunk
        return result
    return router
