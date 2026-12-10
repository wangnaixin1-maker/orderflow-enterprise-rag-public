import json
import logging
import math
from uuid import uuid4

from mcp.types import CallToolResult, TextContent
import asyncio

from mcp import Client as MCPClient
import httpx2


from mcp.client.streamable_http import streamable_http_client

from app.mcp_auth import get_mcp_secret_key
from app.ai_schemas import ProductStockArgs
from app.security import (
    MCP_RESOURCE_URL,
    create_mcp_access_token,
)

logger = logging.getLogger(__name__)
def decode_mcp_tool_result(result: CallToolResult) -> dict:
    """解析本项目MCP工具的成功结果，拒绝执行错误和非法结果。"""

    # 1. 工具执行失败，直接拒绝。
    if result.is_error:
        raise RuntimeError("MCP工具执行失败")

    # 2. 有结构化结果时，检查并返回。
    data = result.structured_content

    if data is not None:
        if not isinstance(data, dict):
            raise RuntimeError("MCP工具返回格式不合法")

        return data

    # 3. 没有结构化结果时，要求只有一个文本块。
    if len(result.content) != 1:
        raise RuntimeError("MCP工具返回格式不合法")

    block = result.content[0]

    if not isinstance(block, TextContent):
        raise RuntimeError("MCP工具返回格式不合法")

    # 4. 将文本解析为JSON，并确认结果为字典。
    try:
        data = json.loads(block.text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("MCP工具返回格式不合法") from exc

    if not isinstance(data, dict):
        raise RuntimeError("MCP工具返回格式不合法")

    return data

async def call_mcp_tool(
    tool_name: str,
    arguments: dict,
    timeout_seconds: float = 10.0,
    *,
    current_user_id: int,
) -> dict:
    """携带当前用户的短期凭证，调用已接入的MCP工具。"""
    if tool_name != "get_product_stock":
        raise ValueError("当前仅接入库存工具")

    if not isinstance(arguments, dict):
        raise ValueError("工具参数必须是字典")
    arguments = ProductStockArgs.model_validate(arguments).model_dump()

    if type(current_user_id) is not int or current_user_id <= 0:
        raise ValueError("当前用户编号必须为正整数")

    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("超时时间必须大于零")

    token = create_mcp_access_token(
        user_id=current_user_id,
        secret_key=get_mcp_secret_key(),
    )

    request_id = uuid4().hex
    logger.info("MCP request start request_id=%s user_id=%s tool=%s endpoint=%s", request_id, current_user_id, tool_name, MCP_RESOURCE_URL)

    async with asyncio.timeout(timeout_seconds):
        async with httpx2.AsyncClient(
            headers={
                "Authorization": f"Bearer {token}",
                "X-Orderflow-Request-ID": request_id,
            },
            timeout=httpx2.Timeout(timeout_seconds),
            trust_env=False,
        ) as http_client:
            transport = streamable_http_client(
                MCP_RESOURCE_URL,
                http_client=http_client,
            )

            async with MCPClient(transport) as client:
                result = await client.call_tool(
                    tool_name,
                    arguments,
                )

                decoded = decode_mcp_tool_result(result)
                logger.info("MCP request complete request_id=%s tool=%s", request_id, tool_name)
                return decoded


def call_mcp_tool_sync(
    tool_name: str,
    arguments: dict,
    timeout_seconds: float = 10.0,
    *,
    current_user_id: int,
) -> dict:
    """供同步工具节点调用带身份凭证的MCP客户端。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "当前线程已有事件循环，应使用 await call_mcp_tool(...)"
        )

    return asyncio.run(
        call_mcp_tool(
            tool_name=tool_name,
            arguments=arguments,
            timeout_seconds=timeout_seconds,
            current_user_id=current_user_id,
        )
    )
