from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Literal

class PurchaseOrderEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    segment_index: int = Field(ge=1)
    quote: str

    @field_validator("quote")
    @classmethod
    def check_quote(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("引用文字不能为空")
        return value


class PurchaseOrderLine(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    sku: str | None = Field(description="原文明示的完整商品编码，保留连字符；仅原文未提供时为null")
    quantity: int | None = Field(description="原文采购数量的整数值，去除计数单位；金额不是数量；仅未提供时为null")
    remark: str | None = Field(description="该行明示的价格偏好、交期等要求原文；没有要求时为null")
    evidence: list[PurchaseOrderEvidence] = Field(min_length=1)

    @field_validator("sku", "remark")
    @classmethod
    def check_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("字段不能为空字符串")
        return value


class PurchaseOrderExtraction(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    items: list[PurchaseOrderLine]


class PurchaseOrderSemanticIssue(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    line_number: int = Field(ge=1)
    field: Literal["sku", "quantity", "remark"]
    code: Literal["VALUE_MISMATCH", "AMBIGUOUS_REQUIREMENT"]
    message: str
    evidence: list[PurchaseOrderEvidence] = Field(min_length=1)

    @field_validator("message")
    @classmethod
    def check_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("复核说明不能为空")
        return value

class PurchaseOrderSemanticReview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    suggestions: list[PurchaseOrderSemanticIssue]


class PurchaseOrderRevisionChanges(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sku: str | None = None
    quantity: int | None = None
    remark: str | None = None


class PurchaseOrderRevisionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_revision: int = Field(ge=1)
    line_number: int = Field(ge=1)
    changes: PurchaseOrderRevisionChanges


class PurchaseOrderDecisionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_revision: int = Field(ge=1)
    decision: Literal["APPROVED", "RETURNED"]


class ApprovedPurchaseOrderCreateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_revision: int = Field(ge=1)
