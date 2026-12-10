from sqlalchemy import Select
from sqlalchemy.orm import Session

from app.models import Order, User

import json
from hashlib import sha256
from uuid import UUID, uuid4

from app.models import OrderReportRun, OrderReportDispatch
def collect_order_report_rows(
    session: Session,
    current_user: User,
    *,
    status: str | None = None,
    user_id: int | None = None,
) -> list[dict]:
    """按当前权限和筛选条件读取订单，返回报表数据行。"""
    if user_id!=None:
        if type(user_id) != int or user_id<=0:
            raise ValueError
    if status!=None:
        if type(status) != str or status not in ["PENDING", "CONFIRMED", "CANCELLED"]:
            raise ValueError
    if current_user.role!="admin":
        if user_id!=None:
            if current_user.id!=user_id:
                raise PermissionError
        else:
            user_id=current_user.id
    # 先建立查询，再逐项添加需要的条件。
    statement = Select(Order)

    if user_id is not None:
        statement = statement.where(Order.user_id == user_id)

    if status is not None:
        statement = statement.where(Order.status == status)

    statement = statement.order_by(Order.id.asc())

    orders = session.scalars(statement).all()

    order_list = []

    for order in orders:
        order_dict = {
            "id": order.id,
            "user_id": order.user_id,
            "status": order.status,
            "total_amount": str(order.total_amount),
        }
        order_list.append(order_dict)

    return order_list


def normalize_order_report_scope(current_user: User, *, status=None, user_id=None) -> dict:
    """Validate proposed filters and freeze the current authorized scope."""
    if user_id is not None and (type(user_id) is not int or user_id <= 0):
        raise ValueError("筛选用户编号必须是正整数")
    if status is not None and (type(status) is not str or status not in {"PENDING", "CONFIRMED", "CANCELLED"}):
        raise ValueError("订单状态不合法")
    if current_user.role != "admin":
        if user_id is not None and user_id != current_user.id:
            raise PermissionError("不能导出其他用户的订单")
        user_id = current_user.id
    return {"user_id": user_id, "status": status}


def order_report_fingerprint(filters: dict) -> str:
    return sha256(json.dumps(filters, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _submit_order_report_in_session(session: Session, current_user: User, *, request_key: str,
                                    status: str | None = None, user_id: int | None = None) -> dict:
    """Caller holds the User lock and owns the transaction; never opens another Session."""
    canonical_key = str(UUID(request_key))
    current_user_id = current_user.id
    filters = normalize_order_report_scope(current_user, status=status, user_id=user_id)

    fingerprint = order_report_fingerprint(filters)

    # 先查同一申请人的同键请求。
    existing_run = session.scalar(
        Select(OrderReportRun).where(
            OrderReportRun.requester_id == current_user_id,
            OrderReportRun.request_key == canonical_key,
        )
    )

    if existing_run is not None:
        if existing_run.request_fingerprint != fingerprint:
            raise ValueError("请求键已用于另一组报表筛选条件")

        existing_dispatch = session.scalar(
            Select(OrderReportDispatch).where(
                OrderReportDispatch.report_run_id == existing_run.id,
            )
        )

        if existing_dispatch is None:
            raise RuntimeError("报表投递记录缺失")

        if (
            existing_run.status not in {
                "PENDING", "RUNNING", "SUCCESS", "FAILED"
            }
            or existing_dispatch.status not in {
                "PENDING",
                "PUBLISHING",
                "PUBLISHED",
                "PUBLISH_UNCONFIRMED",
                "FAILED",
            }
        ):
            raise RuntimeError("报表记录状态异常")

        return {
            "report_run_id": existing_run.id,
            "dispatch_id": existing_dispatch.id,
            "task_id": existing_run.task_id,
            "status": existing_run.status,
            "dispatch_status": existing_dispatch.status,
            "created": False,
        }

    # 没有同键请求，才创建两条新记录。
    report_run = OrderReportRun(
        requester_id=current_user_id,
        request_key=canonical_key,
        request_fingerprint=fingerprint,
        filters=filters,
        task_id=str(uuid4()),
        status="PENDING",
    )

    session.add(report_run)
    session.flush()

    dispatch = OrderReportDispatch(
        report_run_id=report_run.id,
        status="PENDING",
    )

    session.add(dispatch)
    session.flush()

    return {
        "report_run_id": report_run.id,
        "dispatch_id": dispatch.id,
        "task_id": report_run.task_id,
        "status": report_run.status,
        "dispatch_status": dispatch.status,
        "created": True,
    }


def submit_order_report_request(engine, current_user_id: int, *, request_key: str,
                                status: str | None = None, user_id: int | None = None) -> dict:
    """Compatible direct-human submission; intent confirmation reuses its transaction core."""
    if type(current_user_id) is not int or current_user_id <= 0:
        raise ValueError("当前用户编号必须是正整数")
    if type(request_key) is not str or not request_key.strip():
        raise ValueError("请求键必须是非空字符串")
    canonical_key = str(UUID(request_key))
    # Keep invalid argument failures ahead of database access, as in the original contract.
    if user_id is not None and (type(user_id) is not int or user_id <= 0):
        raise ValueError("筛选用户编号必须是正整数")
    if status is not None and (type(status) is not str or status not in {"PENDING", "CONFIRMED", "CANCELLED"}):
        raise ValueError("订单状态不合法")
    with Session(engine) as session, session.begin():
        user = session.get(User, current_user_id, with_for_update=True)
        if user is None:
            raise LookupError("当前用户不存在")
        return _submit_order_report_in_session(session, user, request_key=canonical_key, status=status, user_id=user_id)


# facts = {
    #     "run_status": "PENDING",
    #     "dispatch_status": "PENDING",
    #     "run_attempt_count": 0,
    #     "run_max_attempts": 3,
    #     "dispatch_attempt_count": 0,
    #     "dispatch_max_attempts": 3,
    #     "file_exists": False,
    #     "file_valid": False,
    #     "execution_stopped": True,
    #     "retry_due": True,
    # }
def classify_order_report_recovery(facts: dict) -> dict:
    """根据报表、投递和文件事实，决定下一步处理动作。"""

    if type(facts) is not dict:
        raise ValueError("facts 必须是字典")

    # 必需字段直接取值，缺少字段时保留 KeyError。
    run_status = facts["run_status"]
    dispatch_status = facts["dispatch_status"]
    run_attempt_count = facts["run_attempt_count"]
    run_max_attempts = facts["run_max_attempts"]
    dispatch_attempt_count = facts["dispatch_attempt_count"]
    dispatch_max_attempts = facts["dispatch_max_attempts"]
    file_exists = facts["file_exists"]
    file_valid = facts["file_valid"]
    execution_stopped = facts["execution_stopped"]
    retry_due = facts["retry_due"]

    # 先完成全部输入校验。
    if (
        type(run_status) is not str
        or run_status not in {"PENDING", "RUNNING", "SUCCESS", "FAILED"}
    ):
        raise ValueError("报表运行状态不合法")

    if (
        type(dispatch_status) is not str
        or dispatch_status not in {
            "PENDING",
            "PUBLISHING",
            "PUBLISHED",
            "PUBLISH_UNCONFIRMED",
            "FAILED",
        }
    ):
        raise ValueError("报表投递状态不合法")

    if type(run_attempt_count) is not int or run_attempt_count < 0:
        raise ValueError("执行尝试次数必须是非负整数")

    if type(run_max_attempts) is not int or run_max_attempts <= 0:
        raise ValueError("执行尝试上限必须是正整数")

    if (
        type(dispatch_attempt_count) is not int
        or dispatch_attempt_count < 0
    ):
        raise ValueError("投递尝试次数必须是非负整数")

    if (
        type(dispatch_max_attempts) is not int
        or dispatch_max_attempts <= 0
    ):
        raise ValueError("投递尝试上限必须是正整数")

    if type(file_exists) is not bool:
        raise ValueError("file_exists 必须是布尔值")

    if type(file_valid) is not bool:
        raise ValueError("file_valid 必须是布尔值")

    if type(execution_stopped) is not bool:
        raise ValueError("execution_stopped 必须是布尔值")

    if type(retry_due) is not bool:
        raise ValueError("retry_due 必须是布尔值")

    # 任意一种尝试次数达到上限，就表示预算耗尽。
    budget_exhausted = (
        run_attempt_count >= run_max_attempts
        or dispatch_attempt_count >= dispatch_max_attempts
    )

    # 1. 文件不存在却声称有效，事实互相矛盾。
    if file_valid and not file_exists:
        return {"action": "MANUAL_REVIEW"}

    # 2. 业务已经登记成功，核对文件是否仍然完整。
    if run_status == "SUCCESS":
        if file_exists and file_valid:
            return {"action": "SKIP"}

        return {"action": "MANUAL_REVIEW"}

    # 3. 处理运行中或者失败的报表。
    if run_status in {"RUNNING", "FAILED"}:

        # 没有确认旧执行停止，先等待。
        if not execution_stopped:
            return {"action": "WAIT"}

        # 旧执行已停止，已有有效文件时补登记完成。
        if file_exists and file_valid:
            return {"action": "CHECK_COMPLETION"}

        # 文件存在但无效，需要人工核对。
        if file_exists:
            return {"action": "MANUAL_REVIEW"}

        # 走到这里，已经确定文件不存在。
        # 投递结果仍不明确，不能直接重试。
        if dispatch_status in {"PUBLISHING", "PUBLISH_UNCONFIRMED"}:
            return {"action": "MANUAL_REVIEW"}

        if budget_exhausted or dispatch_status == "FAILED":
            return {"action": "STOP"}

        # 本分支只允许对已确认投递的任务判断执行重试。
        if dispatch_status != "PUBLISHED":
            return {"action": "MANUAL_REVIEW"}

        if not retry_due:
            return {"action": "WAIT"}

        return {"action": "RETRY_EXECUTION"}

    # 4. 其他合法状态已经处理完，剩下的就是 PENDING。

    # 尚未执行却已经出现最终文件，需要人工核对。
    if file_exists:
        return {"action": "MANUAL_REVIEW"}

    if dispatch_status in {"PUBLISHING", "PUBLISH_UNCONFIRMED"}:
        return {"action": "MANUAL_REVIEW"}

    # 已确认投递，等待 Worker 领取。
    if dispatch_status == "PUBLISHED":
        return {"action": "WAIT"}

    if dispatch_status == "FAILED":
        return {"action": "STOP"}

    # 走到这里，投递状态只能是 PENDING。
    if budget_exhausted:
        return {"action": "STOP"}

    if not retry_due:
        return {"action": "WAIT"}

    return {"action": "PUBLISH"}



