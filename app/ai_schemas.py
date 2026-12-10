from pydantic import BaseModel, ConfigDict, Field, field_validator
from uuid import UUID
from sqlalchemy.orm import Mapped
from typing import Literal

class AIChatRequest(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True,)
    question:str=Field(strict=True,min_length=1,max_length=500)

class AIConversationChatRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(strict=True, min_length=1, max_length=500)
    request_key: str = Field(strict=True)
    document_id: int | None = Field(default=None, strict=True, gt=0)

    @field_validator('question')
    @classmethod
    def nonblank_question(cls, value):
        if not value.strip():
            raise ValueError('问题不能为空')
        return value

    @field_validator('request_key')
    @classmethod
    def canonical_key(cls, value):
        return str(UUID(value))

class ProductStockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid",)
    sku:str=Field( strict=True,min_length=1,max_length=32 )

class AIConversationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    title:str=Field( strict=True,min_length=1,max_length=100,default='新对话')
class UserOrderArgs(BaseModel):
    model_config = ConfigDict(extra='forbid',)
    status:Literal["PENDING","CONFIRMED","SHIPPED","CANCELLED"]
    last_id: int | None = Field(default=None, strict=True, ge=1)
    page_size: int = Field(default=20, strict=True, ge=1, le=100)
    user_id: int | None = Field(default=None, strict=True, ge=1)

def build_inventory_tool_definition() -> dict:
        arg=ProductStockArgs.model_json_schema()
        ai_model_descrip={
            "type": "function",
            "function":{
              "name":"get_product_stock",
                "description":"根据 SKU 查询商品名称、当前库存和启用状态",
                "parameters":arg,
            },
        }
        return ai_model_descrip

def build_user_orders_tool_definition() -> dict:
    """生成订单工具说明，告诉模型工具名称、用途和参数格式。"""
    arg=UserOrderArgs.model_json_schema()
    ai_model_descrip={
        "type": "function",
        "function":{
            "name":"get_user_orders",
            "description": (
                "按状态和游标查询订单。省略 user_id 时查询当前登录用户，"
                "查询其他用户需要管理员权限。"
                "PENDING 表示待确认，CONFIRMED 表示已确认，"
                "SHIPPED 表示已发货，CANCELLED 表示已取消。"
            ),
            "parameters":arg,
        },
    }
    return ai_model_descrip
