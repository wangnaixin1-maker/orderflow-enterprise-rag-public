"""HTTP adapters for the persisted order approval services."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import logging

from fastapi import HTTPException
import psycopg
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.checkpoint_runtime import postgres_saver
from app.models import OrderActionProposal, Product
from app.order_action_graph import (
    OrderActionThreadBusyError, _approval_view, _order_action_thread_lock,
    authorized_order_action_config, build_order_action_graph, legacy_checkpoint_missing,
)
from app.orders import get_order_details


logger = logging.getLogger(__name__)


class OrderActionStorageUnavailable(RuntimeError):
    pass


@contextmanager
def order_action_graph_resource(engine):
    from scripts.checkpoint_config import checkpoint_config

    try:
        config = checkpoint_config()
    except ValueError as error:
        raise OrderActionStorageUnavailable("审批保存器配置不可用") from error
    with postgres_saver(config) as saver:
        yield build_order_action_graph(engine, checkpointer=saver)


CONFLICTS = {
    "提案已过期": "ORDER_ACTION_EXPIRED",
    "当前提案状态不允许启动审批图": "ORDER_ACTION_STATE_CONFLICT",
    "当前提案状态不允许处理": "ORDER_ACTION_STATE_CONFLICT",
    "提案已经处理，不能更改选择": "ORDER_ACTION_DECISION_CONFLICT",
    "提案已经执行，不能改为拒绝": "ORDER_ACTION_DECISION_CONFLICT",
    "提案已经拒绝，不能改为同意": "ORDER_ACTION_DECISION_CONFLICT",
    "订单状态已变化，请重新创建提案": "ORDER_ACTION_ORDER_CHANGED",
    "订单金额已变化，请重新创建提案": "ORDER_ACTION_ORDER_CHANGED",
    "订单明细已变化，请重新创建提案": "ORDER_ACTION_ORDER_CHANGED",
    "当前订单已不允许该操作": "ORDER_ACTION_NOT_APPLICABLE",
    "当前检查点不在人工确认节点": "ORDER_ACTION_RECOVERY_BLOCKED",
    "当前检查点不在有效人工确认节点": "ORDER_ACTION_RECOVERY_BLOCKED",
    "当前检查点没有有效的人工中断": "ORDER_ACTION_RECOVERY_BLOCKED",
    "审批图缺少有效完成结果": "ORDER_ACTION_RECOVERY_BLOCKED",
    "审批恢复后仍有待执行节点": "ORDER_ACTION_RECOVERY_BLOCKED",
    "审批图没有返回业务结果": "ORDER_ACTION_RECOVERY_BLOCKED",
    "检查点与提案不匹配": "ORDER_ACTION_RECOVERY_BLOCKED",
    "中断信息格式不合法": "ORDER_ACTION_RECOVERY_BLOCKED",
    "中断信息与提案不匹配": "ORDER_ACTION_RECOVERY_BLOCKED",
    "旧提案检查点来源未核实": "ORDER_ACTION_RECOVERY_BLOCKED",
}


@contextmanager
def order_action_http_errors(proposal_id, user_id):
    try:
        yield
    except HTTPException as error:
        if error.status_code == 409:
            raise HTTPException(409, detail={"error_code": "ORDER_ACTION_NOT_APPLICABLE",
                                            "message": "当前订单不满足执行条件，请重新读取状态。"}) from error
        raise
    except OrderActionThreadBusyError as error:
        raise HTTPException(409, detail={"error_code": "ORDER_ACTION_THREAD_BUSY",
                                        "message": "审批正在处理，请稍后重新读取状态。"}) from error
    except (KeyError, IndexError) as error:
        logger.exception("Unexpected order approval lookup error proposal=%s user=%s", proposal_id, user_id)
        raise HTTPException(500, detail={"error_code": "ORDER_ACTION_INTERNAL_ERROR",
                                        "message": "审批处理异常，请重新读取状态并联系维护人员。"}) from error
    except LookupError as error:
        raise HTTPException(404, detail={"error_code": "ORDER_ACTION_NOT_FOUND",
                                        "message": "提案不存在或无权访问。"}) from error
    except (OrderActionStorageUnavailable, psycopg.Error, DBAPIError) as error:
        logger.error("Order approval storage unavailable proposal=%s user=%s type=%s",
                     proposal_id, user_id, type(error).__name__)
        raise HTTPException(503, detail={"error_code": "ORDER_ACTION_STORAGE_UNAVAILABLE",
                                        "message": "审批存储暂不可用，请重新读取提案状态。"}) from error
    except TimeoutError as error:
        raise HTTPException(503, detail={"error_code": "ORDER_ACTION_OPERATION_TIMEOUT",
                                        "message": "本次处理超时，请重新读取提案状态。"}) from error
    except Exception as error:
        message = str(error)
        code = CONFLICTS.get(message) if isinstance(error, (ValueError, RuntimeError)) else None
        if code:
            safe_message = "审批流程停在当前入口不支持的位置，请读取状态并联系维护人员。" if code == "ORDER_ACTION_RECOVERY_BLOCKED" else message
            raise HTTPException(409, detail={"error_code": code, "message": safe_message}) from error
        logger.exception("Unexpected order approval error proposal=%s user=%s", proposal_id, user_id)
        raise HTTPException(500, detail={"error_code": "ORDER_ACTION_INTERNAL_ERROR",
                                        "message": "审批处理异常，请重新读取状态并联系维护人员。"}) from error


def read_order_action_detail(engine, current_user_id, proposal_id, *, graph_resource=order_action_graph_resource):
    config = authorized_order_action_config(engine, current_user_id, proposal_id)
    with _order_action_thread_lock(engine, config, 5):
        authorized_order_action_config(engine, current_user_id, proposal_id)
        from app.models import User
        from app.ai_tools import get_product_stock

        with Session(engine) as session:
            proposal = session.get(OrderActionProposal, proposal_id)
            current_order = get_order_details(session, proposal.order_id, session.get(User, current_user_id))
            stocks = []
            for product_id in dict.fromkeys(item["product_id"] for item in current_order["items"]):
                product = session.get(Product, product_id)
                if product:
                    stocks.append({"product_id": product_id, **get_product_stock(session, product.sku)})
            detail = {
                "proposal_id": proposal.id, "order_id": proposal.order_id, "action": proposal.action,
                "expected_status": proposal.expected_status, "proposal_status": proposal.status,
                "expires_at": proposal.expires_at.isoformat(), "snapshot": deepcopy(proposal.snapshot),
                "current_order": current_order, "current_stock": stocks,
            }
            active = proposal.status == "PENDING_APPROVAL" and proposal.expires_at > datetime.now(timezone.utc)
        try:
            with graph_resource(engine) as graph:
                snapshot = graph.get_state(config)
                if legacy_checkpoint_missing(snapshot, proposal_id):
                    view = {"graph_status": "RECOVERY_BLOCKED", "interrupt": None, "result": None,
                            "graph_error": {"error_code": "ORDER_ACTION_CHECKPOINT_PROVENANCE_UNKNOWN",
                                            "message": "当前存储未找到原检查点，历史审批状态无法核实。"}}
                elif not snapshot.values and not snapshot.next and not snapshot.tasks:
                    view = {"graph_status": "NOT_STARTED", "interrupt": None, "result": None}
                else:
                    try:
                        view = _approval_view(snapshot, proposal_id)
                    except (ValueError, RuntimeError, LookupError):
                        view = {"graph_status": "RECOVERY_BLOCKED", "interrupt": None, "result": None}
        except (OrderActionStorageUnavailable, psycopg.Error, DBAPIError):
            view = {"graph_status": "UNAVAILABLE", "interrupt": None, "result": None,
                    "graph_error": {"error_code": "ORDER_ACTION_STORAGE_UNAVAILABLE",
                                    "message": "审批存储暂不可读，以下业务状态来自数据库。"}}
        detail.update(view)
        detail["can_start"] = active and detail["graph_status"] == "NOT_STARTED"
        detail["can_resolve"] = active and detail["graph_status"] == "WAITING_APPROVAL"
        return detail
