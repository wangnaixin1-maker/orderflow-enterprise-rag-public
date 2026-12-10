"""Workflow capabilities are server decisions, never instructions from model data."""


class ModelCapabilityError(ValueError):
    code = "MODEL_CAPABILITY_VIOLATION"


def require_structured_content(response) -> str:
    """Structured-only workflows neither register nor dispatch business tools."""
    message = response.message
    if getattr(message, "tool_calls", None):
        raise ModelCapabilityError("结构化处理路径禁止业务工具请求")
    if type(message.content) is not str:
        raise ValueError("模型未返回结构化文本")
    return message.content
