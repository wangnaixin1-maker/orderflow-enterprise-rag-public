import json
from copy import deepcopy

from sqlalchemy.orm import Session
from sqlalchemy import Select, func, or_
from app.database import engine
from app.document_models import (
    Document, DocumentProcessingRun, DocumentVersion, PurchaseOrderReview, PurchaseOrderReviewRevision,
)
from app.models import Order
from app.orders import create_pending_order
from app.product_repository import find_product_by_sku
from app.purchase_order_quality import check_purchase_order_quality_from_db
from app.purchase_order_schemas import PurchaseOrderExtraction
from app.purchase_order_service import read_purchase_order_segments


class PurchaseOrderRevisionConflictError(ValueError):
    """The review advanced beyond the revision supplied by the caller."""


def get_purchase_order_review_detail(current_user_id: int, review_id: int) -> dict:
    """Read one review snapshot for its document owner or assigned reviewer."""
    with Session(engine) as session:
        rows = session.execute(
            Select(PurchaseOrderReview, Document, DocumentProcessingRun, PurchaseOrderReviewRevision)
            .select_from(PurchaseOrderReview)
            .join(DocumentVersion, DocumentVersion.id == PurchaseOrderReview.document_version_id)
            .join(Document, Document.id == DocumentVersion.document_id)
            .join(DocumentProcessingRun, DocumentProcessingRun.id == PurchaseOrderReview.processing_run_id)
            .join(PurchaseOrderReviewRevision, PurchaseOrderReviewRevision.review_id == PurchaseOrderReview.id)
            .where(
                PurchaseOrderReview.id == review_id,
                Document.purpose == "PURCHASE_ORDER",
                DocumentProcessingRun.document_version_id == DocumentVersion.id,
                DocumentProcessingRun.status == "SUCCESS",
                PurchaseOrderReviewRevision.revision <= PurchaseOrderReview.current_revision,
                or_(Document.user_id == current_user_id, PurchaseOrderReview.assigned_reviewer_id == current_user_id),
            )
            .order_by(PurchaseOrderReviewRevision.revision)
        ).all()
        if not rows:
            raise LookupError("审核记录不存在或无权查看")

        review, document, run, original = rows[0]
        current = rows[-1][3]
        if original.revision != 1 or current.revision != review.current_revision:
            raise ValueError("审核版本数据不完整")
        version_id, result_path = review.document_version_id, run.result_path
        detail = {
            "review_id": review.id,
            "document_title": document.title,
            "document_version_id": version_id,
            "processing_run_id": run.id,
            "current_revision": review.current_revision,
            "status": review.status,
            "assigned_reviewer_id": review.assigned_reviewer_id,
            "can_revise": document.user_id == current_user_id and review.status in {"PENDING_REVIEW", "RETURNED"},
            "can_decide": review.assigned_reviewer_id == current_user_id and review.status == "PENDING_REVIEW",
            "can_create_order": document.user_id == current_user_id and review.status == "APPROVED",
            "original_extraction": original.extraction,
            "current_extraction": current.extraction,
            "rule_report": current.rule_report,
            "semantic_review": review.semantic_review,
            "history": [
                {"revision": row.revision, "revised_by": row.revised_by, "decision": row.decision,
                 "decided_by": row.decided_by, "decided_at": row.decided_at}
                for _, _, _, row in rows
            ],
        }

    detail["segments"] = [
        {"segment_index": index, "text": segment["text"],
         "page_number": segment.get("page_number"), "paragraph_number": segment.get("paragraph_number"),
         "source_type": segment.get("source_type", "TEXT"), "layout_warning": segment.get("layout_warning", False)}
        for index, segment in enumerate(read_purchase_order_segments(version_id, result_path), start=1)
    ]
    return detail


def revise_purchase_order_review(
    current_user_id: int,
    review_id: int,
    *,
    expected_revision: int,
    line_number: int,
    changes: dict,
) -> dict:
    with Session(engine) as session, session.begin():
        get_review = session.get(
            PurchaseOrderReview, review_id, with_for_update=True
        )
        if get_review is None:
            raise LookupError("审核记录不存在")

        version = session.get(DocumentVersion, get_review.document_version_id)
        if version is None:
            raise LookupError("文档版本不存在")

        document = session.get(Document, version.document_id)
        if document is None or document.user_id != current_user_id:
            raise LookupError("文档不存在或无权修改")

        # 接着保留你已有的版本检查、状态检查和明细修改代码
        if get_review.current_revision != expected_revision:
            raise PurchaseOrderRevisionConflictError("审核修订版本已变化，请刷新后再修改")

        if get_review.status not in {"PENDING_REVIEW", "RETURNED"}:
            raise ValueError("当前审核状态不允许修改")

        revision_row = session.scalar(
            Select(PurchaseOrderReviewRevision).where(
                PurchaseOrderReviewRevision.review_id == review_id,
                PurchaseOrderReviewRevision.revision == get_review.current_revision,
            )
        )
        if revision_row is None:
            raise LookupError("当前审核修订记录不存在")

        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes 必须是非空字典")

        if set(changes) - {"sku", "quantity", "remark"}:
            raise ValueError("只能修改 sku、quantity 或 remark")

        copy_extraction = deepcopy(revision_row.extraction)
        items = copy_extraction["items"]

        if type(line_number) is not int or not 1 <= line_number <= len(items):
            raise ValueError("明细行号不存在")

        items[line_number - 1].update(changes)
        new_extraction = PurchaseOrderExtraction.model_validate(copy_extraction)
        rule_report = check_purchase_order_quality_from_db(new_extraction)
        revision = get_review.current_revision + 1
        status = "PENDING_REVIEW"

        session.add(
            PurchaseOrderReviewRevision(
                review_id=review_id,
                revision=revision,
                extraction=new_extraction.model_dump(mode="json"),
                rule_report=rule_report,
                revised_by=current_user_id,
            )
        )
        get_review.current_revision = revision
        get_review.status = status

    return {
        "review_id": review_id,
        "revision": revision,
        "status": status,
        "rule_report": rule_report,
    }

def decide_purchase_order_review(
    current_user_id: int,
    review_id: int,
    *,
    expected_revision: int,
    decision: str,
) -> dict:
    with Session(engine) as session, session.begin():
        get_review=session.get(PurchaseOrderReview,review_id,with_for_update=True)
        if not get_review:
            raise LookupError
        assigned_reviewer_id=get_review.assigned_reviewer_id
        if not assigned_reviewer_id or assigned_reviewer_id != current_user_id:
            raise LookupError
        current_revision=get_review.current_revision
        statement=session.scalar(Select(PurchaseOrderReviewRevision).
                       where(
            PurchaseOrderReviewRevision.review_id == review_id,
            PurchaseOrderReviewRevision.revision == current_revision,
        ))
        if not statement:
            raise LookupError
        if current_revision!=expected_revision:
            raise PurchaseOrderRevisionConflictError("审核修订版本已变化，请刷新后再审核")

        status=get_review.status
        if status!="PENDING_REVIEW" or decision not in {"APPROVED","RETURNED"}:
            raise ValueError
        
        if decision == "APPROVED" and statement.rule_report.get("passed") is not True:
            raise ValueError("当前修订未通过规则检查")

        statement.decision = decision
        statement.decided_by = current_user_id
        statement.decided_at = func.now()
        get_review.status = decision

        return {
            "review_id": review_id,
            "revision": current_revision,
            "status": decision,
            "decided_by": current_user_id,
        }

def create_order_from_approved_purchase_order(
    current_user_id: int,
    review_id: int,
    *,
    expected_revision: int,
) -> dict:
    with Session(engine) as session, session.begin():
        get_review=session.get(PurchaseOrderReview,review_id,with_for_update=True)
        if not get_review:
            raise LookupError
        document_version_id=get_review.document_version_id
        get_version=session.get(DocumentVersion,document_version_id,with_for_update=True)

        if not get_version:
            raise LookupError
        document_id=get_version.document_id
        get_document=session.get(Document,document_id)
        if get_document is None or get_document.user_id != current_user_id:
            raise LookupError("文档不存在或无权建单")
        current_revision=get_review.current_revision
        if current_revision!=expected_revision:
            raise PurchaseOrderRevisionConflictError
        review_revision=session.scalar(Select(PurchaseOrderReviewRevision).where(PurchaseOrderReviewRevision.review_id==review_id,PurchaseOrderReviewRevision.revision==current_revision))
        if review_revision is None:
            raise LookupError("当前审核修订不存在")

        if (
                get_review.status != "APPROVED"
                or review_revision.decision != "APPROVED"
                or review_revision.rule_report.get("passed") is not True
        ):
            raise ValueError("当前审核修订不满足建单条件")
        order=session.scalar(Select(Order).where(Order.source_document_version_id==document_version_id))
        if order is not None:
            if order.source_review_revision_id != review_revision.id:
                raise ValueError("该文档版本已使用另一条审核修订建单")

            return {
                "order_id": order.id,
                "status": order.status,
                "total_amount": str(order.total_amount),
                "created": False,
            }

        # 查不到订单，继续第四步：读取通过版明细、查商品、建单


        reviewed_items = review_revision.extraction.get("items")
        if not reviewed_items:
            raise ValueError("当前审核修订没有可建单的明细")

        order_items = []
        for item in reviewed_items:
            sku = item.get("sku")
            quantity = item.get("quantity")

            if not isinstance(sku, str) or not sku.strip():
                raise ValueError("订单明细缺少 SKU")
            if type(quantity) is not int or quantity <= 0:
                raise ValueError("订单数量必须是正整数")

            product = find_product_by_sku(session, sku)
            if product is None:
                raise LookupError(f"商品不存在：{sku}")

            order_items.append({
                "product_id": product.id,
                "quantity": quantity,
            })

        new_order = create_pending_order(session, current_user_id, order_items)
        new_order.source_document_version_id = document_version_id
        new_order.source_review_revision_id = review_revision.id

        return {
            "order_id": new_order.id,
            "status": new_order.status,
            "total_amount": str(new_order.total_amount),
            "created": True,
        }











