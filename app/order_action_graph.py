from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import math
import os
import sys
from time import monotonic
from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import OrderActionProposal, User
from app.orders import get_order_details, resolve_order_action_proposal


def legacy_checkpoint_missing(snapshot, proposal_id):
    """A newly provisioned store cannot prove what happened to older threads."""
    cutoff = os.environ.get('ORDERFLOW_CHECKPOINT_LEGACY_MAX_PROPOSAL_ID')
    if cutoff is None:
        return False
    if not cutoff.isdigit():
        return True
    return (proposal_id <= int(cutoff) and not snapshot.values
            and not snapshot.next and not snapshot.tasks)


def wait_for_order_action_approval(state: dict) -> dict:
    """暂停图，等待用户对订单操作提案作出选择。"""
    proposal_id=state["proposal_id"]
    preview=state["preview"]
    expires_at=state["expires_at"]
    payload={
        "proposal_id": proposal_id,
        "preview": preview,
        "expires_at": expires_at,
    }
    approved=interrupt(payload)
    if type(approved) is not bool:
        raise ValueError("审批选择必须是布尔值")
    return {
        "approved": approved,
    }


def authorized_order_action_config(
    engine,
    current_user_id: int,
    proposal_id: int,
) -> dict:
    """核对当前身份与提案权限，返回对应的检查点配置。"""
    if type(current_user_id) is not int or current_user_id<=0:
        raise ValueError
    if type(proposal_id) is not int or proposal_id<=0:
        raise ValueError
    with Session(engine) as session:
        get_user=session.get(User,current_user_id)
        if not get_user:
            raise LookupError("当前用户不存在")
        get_proposal=session.get(OrderActionProposal,proposal_id)
        if not get_proposal or get_proposal.requester_id!=current_user_id:
            raise LookupError("提案不存在或无权处理")

        get_order_details(session,get_proposal.order_id,get_user)

        return {

                "configurable": {
                    "thread_id": f"order-action-proposal:{proposal_id}",

            }
        }



from time import monotonic

from langgraph.types import Command


def resume_order_action_approval(
    engine,
    graph,
    current_user_id: int,
    proposal_id: int,
    *,
    approved: bool,
) -> dict:
    """经过授权后恢复审批图；调用方负责同线程串行执行。"""

    if type(approved) is not bool:
        raise ValueError("审批选择必须是布尔值")

    # 1. 先授权，再读取检查点。
    config = authorized_order_action_config(
        engine,
        current_user_id,
        proposal_id,
    )

    snapshot = graph.get_state(config)

    if not snapshot.values:
        raise LookupError("审批检查点不存在")

    # 2. 核对检查点绑定的提案。
    graph_proposal_id = snapshot.values.get("proposal_id")

    if (
        type(graph_proposal_id) is not int
        or graph_proposal_id != proposal_id
    ):
        raise ValueError("检查点与提案不匹配")

    # 3. 图已经结束：相同选择直接重放结果。
    if snapshot.next == ():
        saved_approved = snapshot.values.get("approved")
        saved_result = snapshot.values.get("result")

        if (
            type(saved_approved) is not bool
            or type(saved_result) is not dict
        ):
            raise RuntimeError("审批图缺少有效完成结果")

        if saved_approved != approved:
            raise ValueError("提案已经处理，不能更改选择")

        copy_result = saved_result.copy()
        copy_result["replayed"] = True
        return copy_result

    # 4. 尚未结束：必须处于人工确认节点。
    if snapshot.next != ("approval",):
        raise RuntimeError("当前检查点不在人工确认节点")

    if len(snapshot.tasks) != 1:
        raise RuntimeError("当前检查点没有有效的人工中断")

    task = snapshot.tasks[0]

    if (
        task.name != "approval"
        or task.error is not None
        or len(task.interrupts) != 1
    ):
        raise RuntimeError("当前检查点没有有效的人工中断")

    # 5. 取中断对象里的 payload，核对提案编号。
    payload = task.interrupts[0].value

    if type(payload) is not dict:
        raise ValueError("中断信息格式不合法")

    payload_proposal_id = payload.get("proposal_id")

    if (
        type(payload_proposal_id) is not int
        or payload_proposal_id != proposal_id
    ):
        raise ValueError("中断信息与提案不匹配")

    # 6. 把本次选择交给图。
    graph.invoke(
        Command(resume=approved),
        config=config,
        context={
            "current_user_id": current_user_id,
            "deadline_at": monotonic() + 60.0,
        },
        durability="sync",
    )

    # 7. 重新读取保存结果，确认图已经结束。
    snapshot_after = graph.get_state(config)

    if snapshot_after.next:
        raise RuntimeError("审批恢复后仍有待执行节点")

    business_result = snapshot_after.values.get("result")

    if type(business_result) is not dict:
        raise RuntimeError("审批图没有返回业务结果")

    return business_result


class OrderActionState(TypedDict):
    proposal_id: int
    preview: dict
    expires_at: str
    approved: bool | None
    result: dict | None


class OrderActionContext(TypedDict):
    current_user_id: int
    deadline_at: float


def _check_execution_context(context):
    if not context or type(context.get("current_user_id")) is not int or context["current_user_id"] <= 0:
        raise ValueError("本次执行缺少有效用户")
    deadline = context.get("deadline_at")
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("本次执行缺少有效截止时间")
    if monotonic() >= deadline:
        raise TimeoutError("订单审批活动执行已超时")


def build_order_action_graph(engine, *, checkpointer):
    """Compile the approval graph with an explicitly supplied saver."""
    if not isinstance(checkpointer, BaseCheckpointSaver):
        raise ValueError("审批图必须显式提供 checkpointer")

    def execute(state: OrderActionState, runtime: Runtime[OrderActionContext]) -> dict:
        context = runtime.context
        _check_execution_context(context)
        with Session(engine) as session, session.begin():
            user = session.get(User, context["current_user_id"])
            if user is None:
                raise LookupError("当前用户不存在")
            _check_execution_context(context)
            result = resolve_order_action_proposal(
                session, state["proposal_id"], user, approved=state["approved"],
            )
            _check_execution_context(context)
        return {"result": result}

    builder = StateGraph(OrderActionState, context_schema=OrderActionContext)
    builder.add_node("approval", wait_for_order_action_approval)
    builder.add_node("execute", execute)
    builder.add_edge(START, "approval")
    builder.add_edge("approval", "execute")
    builder.add_edge("execute", END)
    return builder.compile(checkpointer=checkpointer)


class OrderActionThreadBusyError(TimeoutError):
    """Another process is starting or resuming this approval thread."""


def _thread_lock_name(engine, thread_id):
    namespace = f"{engine.url.host}:{engine.url.port}/{engine.url.database}:{thread_id}"
    return "orderflow:order-action:" + sha256(namespace.encode()).hexdigest()[:40]


@contextmanager
def _order_action_thread_lock(engine, config, timeout):
    if type(timeout) is not int or timeout < 0:
        raise ValueError("锁等待时间必须是非负整数")
    name = _thread_lock_name(engine, config["configurable"]["thread_id"])
    with engine.connect() as connection:
        try:
            acquired = connection.scalar(text("SELECT GET_LOCK(:name, :timeout)"), {"name": name, "timeout": timeout})
        except Exception:
            connection.invalidate()
            raise
        if acquired != 1:
            if acquired is None:
                connection.invalidate()
                raise RuntimeError("无法确认审批线程锁的申请结果")
            raise OrderActionThreadBusyError("审批线程正在处理，请稍后重试")
        try:
            yield
        finally:
            failed = sys.exc_info()[0] is not None
            try:
                released = connection.scalar(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
                if released != 1:
                    raise RuntimeError("无法确认审批线程锁已释放")
            except Exception:
                connection.invalidate()
                if not failed:
                    raise


def _approval_view(snapshot, proposal_id):
    values = snapshot.values
    if not values:
        raise LookupError("审批检查点不存在")
    if type(values.get("proposal_id")) is not int or values["proposal_id"] != proposal_id:
        raise ValueError("检查点与提案不匹配")
    if snapshot.next == ():
        if type(values.get("approved")) is not bool or type(values.get("result")) is not dict:
            raise RuntimeError("审批图缺少有效完成结果")
        return {"proposal_id": proposal_id, "graph_status": "COMPLETED", "interrupt": None,
                "result": deepcopy(values["result"])}
    if snapshot.next != ("approval",) or len(snapshot.tasks) != 1:
        raise RuntimeError("当前检查点不在有效人工确认节点")
    task = snapshot.tasks[0]
    if task.name != "approval" or task.error is not None or len(task.interrupts) != 1:
        raise RuntimeError("当前检查点没有有效的人工中断")
    payload = task.interrupts[0].value
    if (type(payload) is not dict or type(payload.get("proposal_id")) is not int
            or payload["proposal_id"] != proposal_id):
        raise ValueError("中断信息与提案不匹配")
    return {"proposal_id": proposal_id, "graph_status": "WAITING_APPROVAL",
            "interrupt": deepcopy(payload), "result": None}


def start_order_action_approval(engine, graph, current_user_id: int, proposal_id: int, *,
                                lock_timeout_seconds: int = 5) -> dict:
    """Start a committed proposal, or return its existing checkpoint."""
    config = authorized_order_action_config(engine, current_user_id, proposal_id)
    try:
        with _order_action_thread_lock(engine, config, lock_timeout_seconds):
            authorized_order_action_config(engine, current_user_id, proposal_id)
            snapshot = graph.get_state(config)
            if legacy_checkpoint_missing(snapshot, proposal_id):
                raise RuntimeError("旧提案检查点来源未核实")
            if snapshot.values:
                return _approval_view(snapshot, proposal_id)
            if snapshot.next or snapshot.tasks:
                raise RuntimeError("审批检查点为空但仍有待执行任务")
            with Session(engine) as session:
                proposal = session.get(OrderActionProposal, proposal_id)
                if proposal.status != "PENDING_APPROVAL":
                    raise ValueError("当前提案状态不允许启动审批图")
                if datetime.now(timezone.utc) >= proposal.expires_at:
                    raise ValueError("提案已过期")
                state = {"proposal_id": proposal_id, "preview": deepcopy(proposal.snapshot["preview"]),
                         "expires_at": proposal.expires_at.isoformat(), "approved": None, "result": None}
            graph.invoke(state, config=config, context={"current_user_id": current_user_id,
                         "deadline_at": monotonic() + 60.0}, durability="sync")
            return _approval_view(graph.get_state(config), proposal_id)
    except Exception as error:
        error.add_note(f"proposal_id={proposal_id}, thread_id={config['configurable']['thread_id']}")
        raise


def resume_order_action_approval_serialized(engine, graph, current_user_id: int, proposal_id: int, *,
                                          approved: bool, lock_timeout_seconds: int = 5) -> dict:
    """Serialize the entire authorized read/resume/read sequence across processes."""
    if type(approved) is not bool:
        raise ValueError("审批选择必须是布尔值")
    config = authorized_order_action_config(engine, current_user_id, proposal_id)
    try:
        with _order_action_thread_lock(engine, config, lock_timeout_seconds):
            return resume_order_action_approval(engine, graph, current_user_id, proposal_id, approved=approved)
    except Exception as error:
        error.add_note(f"proposal_id={proposal_id}, thread_id={config['configurable']['thread_id']}")
        raise







# {
#     "proposal_id": 70,
#     "preview": {
#         "order_id": 10,
#         "action": "CONFIRM",
#         "expected_status": "PENDING",
#         "target_status": "CONFIRMED",
#         "can_apply": True,
#         "reasons": [],
#         "stock_changes": [
#             {"product_id": 42, "delta": -12}
#         ],
#     },
#     "expires_at": "2026-11-11T08:05:00+00:00",
# }
