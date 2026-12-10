"""Isolated M4 plan for document evidence and explicit live-stock requests."""

import re

from app.chat_routing import ChatPlan, build_chat_plan
from app.m4_lexical import WIDTH, identifier_terms
from app.m4_query_understanding import plan_query


STOCK_AND_MINIMUM = re.compile(
    r"(?:请\s*)?(?:查询|查看|查)?\s*(?:SKU\s*[:：]?\s*)?(?P<sku>[A-Z0-9-]+)\s*(?:的\s*)?"
    r"(?:现在有多少(?:件|货)?|(?:当前|实时)库存(?:有多少|是多少|多少)?)"
    r"\s*(?:[，,。？?]\s*|并\s*|以及\s*)+(?:并\s*)?"
    r"(?:低于|说明|查询)?(?P<minimum>最低(?:安全)?(?:备货|库存)(?:标准|量))(?:吗|是多少|多少)?"
    r"\s*[。？?]?", re.IGNORECASE,
)


def plan_routes(question, history=(), *, document_id=None):
    """Return the graph's existing ChatPlan contract for each explicit request."""
    base = build_chat_plan(question, history, document_id=document_id)
    normalized = question.strip().translate(WIDTH)
    mixed = STOCK_AND_MINIMUM.fullmatch(normalized)
    if mixed and base.mode != "CLARIFY":
        sku = mixed["sku"].upper()
        if identifier_terms(sku) == (sku,):
            return (ChatPlan("AUTO", f"查询 SKU {sku} 的当前库存", base.document_id),
                    ChatPlan("DOCUMENT", f"{sku} 的{mixed['minimum']}是多少？", base.document_id))
    resolution = plan_query(question, history)
    if resolution.kind == "clarify":
        return (ChatPlan("CLARIFY", "", base.document_id, "请明确这次查询的对象或场景。"),)
    if resolution.kind != "standalone" and base.mode != "CLARIFY":
        return (ChatPlan("DOCUMENT", resolution.query, base.document_id),)
    return (base,)
