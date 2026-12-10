import json
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import Select
from sqlalchemy.orm import Session

from app.ai_client import request_purchase_order_model
from app.database import engine
from app.document_models import DocumentVersion, DocumentProcessingRun, Document
from app.purchase_order_schemas import PurchaseOrderExtraction

from app.document_paths import DOCUMENT_RESULT_ROOT


def validate_purchase_order_extraction(
    raw_output: str,
    segments: list[dict],
) -> PurchaseOrderExtraction:
    data = json.loads(raw_output)
    result = PurchaseOrderExtraction.model_validate(data)

    for item in result.items:
        for evidence in item.evidence:
            segment_index = evidence.segment_index

            if segment_index > len(segments):
                raise ValueError("引用段落不存在")

            original_text = segments[segment_index - 1]["text"]

            if evidence.quote not in original_text:
                raise ValueError("引用文字不在原文中")

    return result



def extract_purchase_order_fields(
    current_user_id: int,
    document_version_id: int,
    processing_run_id: int,
    *,
    request_model: Callable[[list[dict]], str] = request_purchase_order_model,
) -> PurchaseOrderExtraction:
    extraction, _ = extract_purchase_order_with_segments(
        current_user_id, document_version_id, processing_run_id, request_model=request_model,
    )
    return extraction


def extract_purchase_order_with_segments(
    current_user_id: int,
    document_version_id: int,
    processing_run_id: int,
    *,
    request_model: Callable[[list[dict]], str] = request_purchase_order_model,
) -> tuple[PurchaseOrderExtraction, list[dict]]:
    """Extract fields and retain the same authorized source for semantic review."""
    if type(current_user_id) is not int or current_user_id<=0:
        raise ValueError
    if type(document_version_id) is not int or document_version_id<=0:
        raise ValueError
    if type(processing_run_id) is not int or processing_run_id<=0:
        raise ValueError
    with Session(engine) as session:
        select_processing=Select(DocumentProcessingRun).where(
            DocumentProcessingRun.id == processing_run_id,
            DocumentProcessingRun.document_version_id==document_version_id
        )
        scalar_processing =session.scalar(select_processing)
        if not scalar_processing:
            raise LookupError
        Version=session.get(DocumentVersion, document_version_id)
        if not Version:
            raise LookupError
        document_id=Version.document_id
        get_document=session.get(Document, document_id)
        if not get_document:
            raise LookupError
        if get_document.user_id!=current_user_id:
            raise LookupError
        if get_document.purpose!="PURCHASE_ORDER":
            raise ValueError
        if scalar_processing.status!="SUCCESS":
            raise ValueError
        result_path=scalar_processing.result_path

    segments = read_purchase_order_segments(document_version_id, result_path)
    raw_output = request_model(segments)
    return validate_purchase_order_extraction(raw_output, segments), segments


def read_purchase_order_segments(document_version_id: int, result_path: str | None) -> list[dict]:
    """Read the parse result after the caller has authorized its document and run."""
    if type(result_path) is not str or not result_path.strip():
        raise ValueError("解析结果路径不合法")

    relative_path = Path(result_path)
    if relative_path.anchor:
        raise ValueError("解析结果路径不合法")
    storage_root = DOCUMENT_RESULT_ROOT.resolve()
    full_path = (storage_root / relative_path).resolve()

    if not full_path.is_relative_to(storage_root):
        raise ValueError("解析结果路径不合法")

    if not full_path.is_file():
        raise FileNotFoundError("解析结果文件不存在")

    with full_path.open("r", encoding="utf-8") as source:
        parsed_result = json.load(source)

    if not isinstance(parsed_result, dict):
        raise ValueError("解析结果必须是 JSON 对象")

    file_version_id = parsed_result.get("document_version_id")
    if type(file_version_id) is not int or file_version_id != document_version_id:
        raise ValueError("解析结果的文档版本不匹配")

    segments = parsed_result.get("segments")
    if not isinstance(segments, list) or not segments:
        raise ValueError("解析结果缺少有效段落")

    for segment in segments:
        if not isinstance(segment, dict):
            raise ValueError("段落必须是字典")

        text = segment.get("text")
        if type(text) is not str or not text.strip():
            raise ValueError("段落文字不能为空")

    return segments
    # full_path=result_path \ DOCUMENT_RESULT_ROOT
    # segments_list=full_path.
    # if segments_list["document_version_id"]!=document_version_id:
    #     raise ValueError
    # segments=segments_list["segments"]
    # if not segments:
    #     raise ValueError
    # for segment in segments:
    #     if segment["text"].strip()=="":
    #         raise ValueError
    #
    # raw_output=request_model(segments)
    # result=validate_purchase_order_extraction(raw_output,segments)
    # return result











# segments = [
#     {"text": "采购单"},
#     {"text": "LAB-A，12 件，周五前送达。"},
#     {"text": "LAB-B"},
# ]
#
# raw_output = """
# {
#   "items": [
#     {
#       "sku": "LAB-A",
#       "quantity": 12,
#       "remark": "周五前送达",
#       "evidence": [
#         {"segment_index": 2, "quote": "12 件"}
#       ]
#     }
#   ]
# }
# """
