import json
import logging
import re
from collections.abc import Callable

from pydantic import ValidationError
from app.model_policy import ModelCapabilityError

from app.ai_client import request_purchase_order_model, request_purchase_order_semantic_model
from app.purchase_order_schemas import (
    PurchaseOrderExtraction,
    PurchaseOrderSemanticReview,
)
from app.purchase_order_quantities import explicit_quantities


def validate_purchase_order_semantic_review(
    raw_output: str,
    extraction: PurchaseOrderExtraction,
    segments: list[dict],
) -> PurchaseOrderSemanticReview:
    if not isinstance(raw_output, str):
        raise json.JSONDecodeError("复核模型未返回 JSON 文本", "", 0)
    data = json.loads(raw_output)
    result = PurchaseOrderSemanticReview.model_validate(data)

    for suggestion in result.suggestions:
        if suggestion.line_number > len(extraction.items):
            raise ValueError("复核明细行号不存在")

        for evidence in suggestion.evidence:
            segment_index = evidence.segment_index
            if segment_index > len(segments):
                raise ValueError("引用段落不存在")

            original_text = segments[segment_index - 1]["text"]
            if evidence.quote not in original_text:
                raise ValueError("引用文字不在原文中")
            line=extraction.items[suggestion.line_number-1]
            if evidence.segment_index not in {e.segment_index for e in line.evidence}:
                raise ValueError("复核引用不属于该明细的原文段落")
            named_skus={item.sku for item in extraction.items if item.sku and re.search(
                r'(?<![A-Za-z0-9_-])'+re.escape(item.sku)+r'(?![A-Za-z0-9_-])',evidence.quote)}
            if line.sku and named_skus and line.sku not in named_skus:
                raise ValueError("复核引用指向另一条明细的商品")

    retained=[]
    for suggestion in result.suggestions:
        line=extraction.items[suggestion.line_number-1]
        if suggestion.field=='quantity' and suggestion.code=='VALUE_MISMATCH':
            quantities=set().union(*(explicit_quantities(e.quote) for e in suggestion.evidence))
            # Missing values are already deterministic rule blockers. Do not claim
            # a fabricated extracted number, or a mismatch of 30 and "30个".
            if line.quantity is None or quantities=={line.quantity}:
                logging.getLogger(__name__).info('semantic suggestion withheld line=%s reason=%s',suggestion.line_number,'MISSING_VALUE' if line.quantity is None else 'EQUIVALENT_COUNT')
                continue
        retained.append(suggestion)
    result=result.model_copy(update={'suggestions':retained})

    return result


def review_purchase_order_semantics(
    extraction: PurchaseOrderExtraction,
    segments: list[dict],
    rule_report: dict,
    *,
    request_model: Callable[[PurchaseOrderExtraction, list[dict]], str] = request_purchase_order_semantic_model,
) -> dict:
    error_code = None
    suggestions = None

    try:
        raw_output = request_model(extraction, segments)
    except ModelCapabilityError:
        error_code = "MODEL_CAPABILITY_VIOLATION"
    except TimeoutError:
        error_code = "MODEL_TIMEOUT"
    except Exception:
        error_code = "MODEL_ERROR"
    else:
        try:
            review = validate_purchase_order_semantic_review(
                raw_output, extraction, segments
            )
        except json.JSONDecodeError:
            error_code = "INVALID_JSON"
        except ValidationError:
            error_code = "INVALID_SCHEMA"
        except ValueError:
            error_code = "INVALID_REFERENCE"
        else:
            suggestions = review.model_dump()["suggestions"]

    return {
        "rule_report": rule_report,
        "semantic_review": {
            "status": "COMPLETED" if error_code is None else "FAILED",
            "error_code": error_code,
            "suggestions": suggestions,
        },
    }


def review_purchase_order_document(
    current_user_id: int,
    document_version_id: int,
    processing_run_id: int,
    *,
    request_extraction_model: Callable[[list[dict]], str] = request_purchase_order_model,
    request_review_model: Callable[[PurchaseOrderExtraction, list[dict]], str] = request_purchase_order_semantic_model,
) -> dict:
    """Run extraction, catalog checks and advisory review on one authorized parse result."""
    from app.purchase_order_quality import check_purchase_order_quality_from_db
    from app.purchase_order_service import extract_purchase_order_with_segments

    extraction, segments = extract_purchase_order_with_segments(
        current_user_id, document_version_id, processing_run_id,
        request_model=request_extraction_model,
    )
    rule_report = check_purchase_order_quality_from_db(extraction)
    return review_purchase_order_semantics(
        extraction, segments, rule_report, request_model=request_review_model,
    )


# def review_purchase_order_semantics(
#     extraction: PurchaseOrderExtraction,
#     segments: list[dict],
#     rule_report: dict,
#     *,
#     request_model: Callable[[PurchaseOrderExtraction, list[dict]], str],
# ) -> dict:
#     error_code=None
#     status="COMPLETED"
#     try:
#         model_result=request_model(extraction,segments)
#         purchased_model_result = validate_purchase_order_semantic_review(model_result, extraction, segments)
#     finally:
#
#         model_failed = sys.exc_info()[0]
#         if model_failed=="TimeoutError":
#             error_code="MODEL_TIMEOUT"
#         elif model_failed=="json.JSONDecodeError":
#             error_code="INVALID_JSON"
#         elif model_failed=="ValidationError":
#             error_code="INVALID_SCHEMA"
#         elif model_failed=="ValueError":
#             error_code="MODEL_ERROR"
#         elif model_failed=="行号或原文引用错误":
#             error_code="INVALID_REFERENCE"
#     if error_code!=None:
#         status = "FAILED"
#
#     return {
#         "rule_report": rule_report,
#         "semantic_review":{
#             "status": status,
#             "error_code": error_code,
#             "suggestions":purchased_model_result,
#
#         }
#     }








# segments = [
#     {"text": "采购单"},
#     {"text": "SKU：LAB-A，数量：12 件。"},
# ]
#
# extraction = PurchaseOrderExtraction.model_validate({
#     "items": [
#         {
#             "sku": "LAB-A",
#             "quantity": 120,
#             "remark": None,
#             "evidence": [{"segment_index": 2, "quote": "数量：12 件"}],
#         }
#     ]
# })
#
# raw_output = """
# {
#   "suggestions": [
#     {
#       "line_number": 1,
#       "field": "quantity",
#       "code": "VALUE_MISMATCH",
#       "message": "提取数量为 120，原文写的是 12 件。",
#       "evidence": [{"segment_index": 2, "quote": "数量：12 件"}]
#     }
#   ]
# }
# """
