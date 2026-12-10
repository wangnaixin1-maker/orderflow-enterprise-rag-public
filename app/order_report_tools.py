import json



def submit_order_report_tool(
    engine,
    current_user_id: int,
    arguments: dict,
    *,
    request_key: str,
    ai_run_id: int | None = None,
    model_call_count: int | None = None,
    tool_call_index: int | None = None,
) -> dict:
    """模型只能提出待人确认的范围；不提交run/dispatch。"""

    if type(arguments) is not dict:
        raise ValueError("arguments 必须是字典")

    for field in arguments:
        if field not in ("status", "user_id"):
            raise ValueError("只允许 status 和 user_id 字段")

    status = arguments.get("status")
    user_id = arguments.get("user_id")

    from app.order_report_intents import propose_order_report
    result = propose_order_report(
        engine,
        current_user_id,
        ai_run_id=ai_run_id,
        model_call_count=model_call_count,
        tool_call_index=tool_call_index,
        request_key=request_key,
        status=status,
        user_id=user_id,
    )

    return result
ORDER_REPORT_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_order_report",
        "description": (
            "提出订单 Excel 导出范围，保存待确认意图。"
            "用户必须在页面核对范围并确认，才会提交后台生成；工具不能确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": [
                        "PENDING",
                        "CONFIRMED",
                        "CANCELLED",
                    ],
                    "description": "订单状态；省略时不按状态筛选",
                },
                "user_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "查询目标用户编号，权限由后端检查；"
                        "省略时员工查询本人，管理员查询全部用户"
                    ),
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}

from uuid import NAMESPACE_URL, uuid5


def build_order_report_tool_request_key(
    ai_run_id: int,
    model_call_count: int,
    tool_call_index: int,
) -> str:
    """根据后端工具调用位置，生成稳定的报表申请键。"""
    if type(ai_run_id) is not int or ai_run_id<=0:
        raise ValueError
    if type(model_call_count) is not int or model_call_count<=0:
        raise ValueError
    if type(tool_call_index) is not int or tool_call_index<0:
        raise ValueError
    name = f"orderflow:order-report:{ai_run_id}:{model_call_count}:{tool_call_index}"

    return str(uuid5(NAMESPACE_URL, name))





