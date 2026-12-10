"""Authorized first-revision creation; extraction/review models never hold a Session."""
from hashlib import sha256
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import engine
from app.document_models import Document, DocumentVersion, DocumentProcessingRun, PurchaseOrderReview, PurchaseOrderReviewRevision
from app.models import User
from app.purchase_order_service import extract_purchase_order_with_segments
from app.purchase_order_quality import check_purchase_order_quality_from_db
from app.purchase_order_semantic_quality import review_purchase_order_semantics
from app.ai_client import request_purchase_order_model, request_purchase_order_semantic_model


class PurchaseReviewCreationConflict(ValueError):
    pass


def _authorize(session, actor, version_id, run_id, reviewer_id, *, lock=False):
    version=session.get(DocumentVersion,version_id,with_for_update=lock)
    document=session.get(Document,version.document_id) if version else None
    run=session.get(DocumentProcessingRun,run_id)
    if (document is None or document.user_id!=actor or document.purpose!='PURCHASE_ORDER'
            or run is None or run.document_version_id!=version_id):
        raise LookupError('采购单版本或解析记录不存在')
    if run.status!='SUCCESS':
        raise PurchaseReviewCreationConflict('解析未成功，不能发起审核')
    reviewer=session.get(User,reviewer_id)
    if reviewer is None or reviewer.role!='admin':
        raise ValueError('请选择当前可用的管理员审核人')
    return version,run


def _existing(session,version_id,run_id,reviewer_id):
    rows=list(session.scalars(select(PurchaseOrderReview).where(
        PurchaseOrderReview.document_version_id==version_id, PurchaseOrderReview.processing_run_id==run_id,
    ).order_by(PurchaseOrderReview.id)))
    if len(rows)>1:
        raise PurchaseReviewCreationConflict('该解析来源已有多条历史审核，请人工选择原审核记录')
    if rows:
        if rows[0].assigned_reviewer_id!=reviewer_id:
            raise PurchaseReviewCreationConflict('该来源已指定另一位审核人，请读取原审核')
        return rows[0]


def _result(review,created):
    return dict(review_id=review.id,current_revision=review.current_revision,status=review.status,created=created)


def list_purchase_order_reviewers(current_user_id: int) -> list[dict]:
    with Session(engine) as session:
        if session.get(User,current_user_id) is None:raise LookupError('用户不存在')
        return [dict(id=user.id,username=user.username) for user in session.scalars(
            select(User).where(User.role=='admin').order_by(User.id))]


def find_purchase_order_review(current_user_id:int,document_version_id:int,processing_run_id:int) -> dict:
    with Session(engine) as session:
        version=session.get(DocumentVersion,document_version_id)
        document=session.get(Document,version.document_id) if version else None
        if document is None or document.user_id!=current_user_id or document.purpose!='PURCHASE_ORDER':
            raise LookupError('采购来源不存在')
        rows=list(session.scalars(select(PurchaseOrderReview).where(
            PurchaseOrderReview.document_version_id==document_version_id,
            PurchaseOrderReview.processing_run_id==processing_run_id)))
        if len(rows)!=1:raise LookupError('审核尚未创建或来源不唯一')
        return _result(rows[0],False)


def create_purchase_order_review(current_user_id: int, document_version_id: int, *,
                                processing_run_id: int, assigned_reviewer_id: int,
                                request_extraction_model=request_purchase_order_model,
                                request_review_model=request_purchase_order_semantic_model) -> dict:
    for value in [current_user_id,document_version_id,processing_run_id,assigned_reviewer_id]:
        if type(value) is not int or value<=0:raise ValueError('编号必须为正整数')
    with Session(engine) as session:
        _authorize(session,current_user_id,document_version_id,processing_run_id,assigned_reviewer_id)
        old=_existing(session,document_version_id,processing_run_id,assigned_reviewer_id)
        if old:return _result(old,False)
    # The authorized reader closes its own Session before model/file IO.
    extraction,segments=extract_purchase_order_with_segments(
        current_user_id,document_version_id,processing_run_id,request_model=request_extraction_model,
    )
    rule_report=check_purchase_order_quality_from_db(extraction)
    reports=review_purchase_order_semantics(extraction,segments,rule_report,request_model=request_review_model)
    key=sha256(f'purchase-review:{document_version_id}:{processing_run_id}'.encode()).hexdigest()
    try:
        with Session(engine) as session,session.begin():
            _authorize(session,current_user_id,document_version_id,processing_run_id,assigned_reviewer_id,lock=True)
            old=_existing(session,document_version_id,processing_run_id,assigned_reviewer_id)
            if old:return _result(old,False)
            review=PurchaseOrderReview(document_version_id=document_version_id,processing_run_id=processing_run_id,
                current_revision=1,status='PENDING_REVIEW',assigned_reviewer_id=assigned_reviewer_id,
                semantic_review=reports['semantic_review'],creation_key=key)
            session.add(review);session.flush()
            session.add(PurchaseOrderReviewRevision(review_id=review.id,revision=1,
                extraction=extraction.model_dump(mode='json'),rule_report=rule_report,revised_by=current_user_id))
            session.flush()
            return _result(review,True)
    except IntegrityError:
        # Protect against a non-cooperating concurrent creator as well as version locking.
        with Session(engine) as session:
            _authorize(session,current_user_id,document_version_id,processing_run_id,assigned_reviewer_id)
            old=_existing(session,document_version_id,processing_run_id,assigned_reviewer_id)
            if old:return _result(old,False)
        raise
