from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import FileResponse
from httpx import HTTPError
from ollama import ResponseError
from app.model_policy import ModelCapabilityError
from app.purchase_order_submission import (
    PurchaseReviewCreationConflict,create_purchase_order_review,list_purchase_order_reviewers,find_purchase_order_review,
)


class PurchaseReviewStart(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    processing_run_id:int=Field(gt=0)
    assigned_reviewer_id:int=Field(gt=0)


def build_purchase_submission_router(get_current_user):
    router=APIRouter()

    @router.get('/purchase-order-reviewers')
    def reviewers(current_user=Depends(get_current_user)):
        return {'items':list_purchase_order_reviewers(current_user.id)}

    @router.get('/purchase-document-versions/{version_id}/purchase-order-review')
    @router.get('/document-versions/{version_id}/purchase-order-review')
    def locate(version_id:int=Path(gt=0),processing_run_id:int=Query(gt=0),current_user=Depends(get_current_user)):
        try:return find_purchase_order_review(current_user.id,version_id,processing_run_id)
        except LookupError:raise HTTPException(404,detail={'code':'PURCHASE_REVIEW_NOT_FOUND'}) from None

    @router.post('/purchase-document-versions/{version_id}/purchase-order-review')
    @router.post('/document-versions/{version_id}/purchase-order-review')
    def start(data:PurchaseReviewStart,response:Response,version_id:int=Path(gt=0),current_user=Depends(get_current_user)):
        try:
            result=create_purchase_order_review(current_user.id,version_id,**data.model_dump())
        except LookupError:
            raise HTTPException(404,detail={'code':'PURCHASE_SOURCE_NOT_FOUND'}) from None
        except ModelCapabilityError:
            raise HTTPException(502,detail={'code':'MODEL_CAPABILITY_VIOLATION'}) from None
        except PurchaseReviewCreationConflict:
            raise HTTPException(409,detail={'code':'PURCHASE_REVIEW_CREATION_CONFLICT'}) from None
        except TimeoutError:
            raise HTTPException(504,detail={'code':'MODEL_TIMEOUT'}) from None
        except (OSError,HTTPError,ResponseError):
            raise HTTPException(503,detail={'code':'PURCHASE_MODEL_UNAVAILABLE'}) from None
        except ValueError:
            raise HTTPException(422,detail={'code':'INVALID_PURCHASE_REVIEW'}) from None
        response.status_code=201 if result['created'] else 200
        return result

    @router.get('/purchase-order-reviews/{review_id}/file')
    def source(review_id:int=Path(gt=0),current_user=Depends(get_current_user)):
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        from app.database import engine
        from app.document_models import PurchaseOrderReview,DocumentVersion,Document
        from app.document_paths import DOCUMENT_STORAGE_ROOT,stored_path
        with Session(engine) as session:
            row=session.execute(select(PurchaseOrderReview,DocumentVersion,Document)
                .join(DocumentVersion,PurchaseOrderReview.document_version_id==DocumentVersion.id)
                .join(Document,DocumentVersion.document_id==Document.id)
                .where(PurchaseOrderReview.id==review_id)).first()
            if row is None or current_user.id not in {row[0].assigned_reviewer_id,row[2].user_id}:
                raise HTTPException(404,detail={'code':'PURCHASE_SOURCE_NOT_FOUND'})
            relative,filename=row[1].storage_path,row[1].original_filename
        try:path=stored_path(DOCUMENT_STORAGE_ROOT,relative)
        except ValueError:raise HTTPException(404,detail={'code':'PURCHASE_SOURCE_NOT_FOUND'}) from None
        if not path.is_file():raise HTTPException(404,detail={'code':'PURCHASE_SOURCE_NOT_FOUND'})
        return FileResponse(path,filename=filename)

    return router
