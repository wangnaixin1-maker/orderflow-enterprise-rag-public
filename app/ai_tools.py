from sqlalchemy.orm import Session
from app.database import engine
from app.product_repository import find_product_by_sku
from app.ai_schemas import ProductStockArgs
from app.orders import list_orders_cursor
from app.models import User
from app.ai_schemas import UserOrderArgs
from app.order_report_tools import submit_order_report_tool
###########模型回复#####################
# {
#   "message": {
#     "role": "assistant",
#     "content": "",
#     "tool_calls": [
#       {
#         "function": {
#           "name": "get_product_stock",
#           "arguments": {
#             "sku": "P003"
#           }
#         }
#       }
#     ]
#   }
# }


def get_product_stock(session: Session, sku: str) -> dict:
    product_sku=find_product_by_sku(session, sku)
    if product_sku is not None:
        found=True
        return {
            "found": found,
            "sku": product_sku.sku,
            "name": product_sku.name,
            "stock": product_sku.stock,
            "is_active": product_sku.is_active,
        }
    else:
        found=False
        return {
            "found": found,
            "sku": sku,
        }

def execute_inventory_tool(
    session: Session,
    tool_name: str,
    arguments: dict,
) -> dict:
    args = ProductStockArgs.model_validate(arguments)
    if tool_name!="get_product_stock":
        raise ValueError("不支持的工具")

    return get_product_stock(session,args.sku)

def get_user_orders(
    session: Session,
    user_id: int,
    status: str,
    last_id: int | None = None,
    page_size: int = 20,
) -> dict:
    """查询后端指定用户的订单，返回订单列表和下一页游标。"""
    list_orders=list_orders_cursor(
        session,
        user_id,
        status,
        last_id,
            page_size,
            )
    list_orders_result=[]
    for order in list_orders:
        response_item={}
        response_item["id"]=order.id
        response_item["user_id"]=order.user_id
        response_item["status"]=order.status
        response_item["total_amount"]=str(order.total_amount)
        list_orders_result.append( response_item )

    next_last_id = None

    if list_orders_result:
        next_last_id = list_orders_result[-1]["id"]

    return {
        "items":list_orders_result,
        "next_last_id":next_last_id,
        "query": {
            "user_id": user_id,
            "status": status,
            "page_size": page_size,
        },
    }


def execute_ai_tool(
    session: Session,
    current_user: User,
    tool_name: str,
    arguments: dict,
    *,
    report_engine=None,
    report_request_key: str | None = None,
    report_ai_run_id: int | None = None,
    report_model_call_count: int | None = None,
    report_tool_call_index: int | None = None,
) -> dict:
    """执行工具，并限制订单查询范围。"""

    # 第一条路：库存工具，交给已有函数处理
    if tool_name == "get_product_stock":
        return execute_inventory_tool(session, tool_name, arguments)

    # 能走到这里，说明不是库存工具
    # 如果也不是订单工具，就拒绝
    if tool_name=="submit_order_report":
        if report_engine==None or report_request_key==None :
            raise ValueError("缺少报表执行上下文")
        report=submit_order_report_tool(
            report_engine,current_user.id,arguments,request_key=report_request_key,
            ai_run_id=report_ai_run_id,model_call_count=report_model_call_count,
            tool_call_index=report_tool_call_index,
        )
        return report
    if tool_name != "get_user_orders":
        raise ValueError("不支持的工具")

    # 第二条路：订单工具，先校验参数
    order_args = UserOrderArgs.model_validate(arguments)

    # 默认只能查当前登录用户
    query_user_id = current_user.id

    # 模型指定了查询对象时，再检查权限
    if order_args.user_id is not None:
        if current_user.role == "admin":
            query_user_id = order_args.user_id
        elif order_args.user_id != current_user.id:
            raise PermissionError("无权查询其他用户订单")

    # 确定允许查询谁之后，才真正查询订单
    return get_user_orders(
        session,
        query_user_id,
        order_args.status,
        order_args.last_id,
        order_args.page_size,
    )
